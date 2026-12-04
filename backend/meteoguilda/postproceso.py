"""Postproceso estadístico de la temperatura de los modelos en los lugares verificados (dic-2026).

Con lo que guarda la verificación (verif.py: previsto a 12 y 24 h frente a lo medido por estaciones de altitud parecida, reducido a la altitud
del lugar) se aprende, para cada modelo y lugar:

1. **Sesgo según la hora del día.** Error medio (previsto − medido) en las cuatro horas de verificación (00, 06, 12 y 18 UTC), con las
   comparaciones recientes pesando más (semivida de SEMIVIDA_DIAS) y **contracción bayesiana**: con pocas comparaciones la corrección se
   acerca a la del modelo en todo el día, y esta a cero. Entre esas horas se interpola. Corrección acotada a ±MAX_CORRECCION °C.
2. **Peso en la media.** El error que queda tras quitar el sesgo mide lo fiable que es cada modelo en el lugar: peso = 1/varianza de ese
   error (lo habitual al combinar estimaciones), relativo a la media y acotado a PESO_MIN–PESO_MAX para que ninguno mande ni desaparezca.

Solo la temperatura: el viento y la lluvia medidos dependen demasiado de dónde está la estación. Las cifras crudas de cada modelo siguen en la
verificación, y la previsión combinada y corregida se verifica como un modelo más («Guilda»): así se ve si de verdad mejora.
Se apaga con MG_POSTPROCESO=0. Nunca lanza: sin datos o con la base caída, la previsión sale sin corregir."""
from __future__ import annotations

import copy
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone

from . import openmeteo
from .db import pool

log = logging.getLogger("meteoguilda.postproceso")

VENTANA_DIAS = 21
SEMIVIDA_DIAS = 10.0
K_CONTRACCION = 3.0         # comparaciones «equivalentes» con las que se corrige la mitad del sesgo observado (error típico ~1,5 °C)
MIN_NEFF = 6.0              # comparaciones efectivas mínimas de un modelo para corregirlo
MAX_CORRECCION = 5.0
PESO_MIN, PESO_MAX = 0.33, 3.0
VAR_MIN = 0.25              # °C² (error típico de 0,5 °C): suelo de la varianza, para que un modelo con suerte no se dispare
HORAS = (0, 6, 12, 18)      # UTC, las horas en que se verifica
TTL = 600
PSEUDO = ("guilda", "media", "conjunto")   # «modelos» que no son modelos: la previsión combinada (corregida) y la media simple, guardadas para verificarlas

_cache: dict[str, tuple[float, dict | None]] = {}


def activo() -> bool:
    return os.environ.get("MG_POSTPROCESO", "1") != "0"


def _filas(lugar: str) -> list[dict]:
    with pool().connection() as con:
        return con.execute(
            "SELECT modelo, valida, pred_c - obs_c AS e FROM verif_pred WHERE lugar = %s AND obs_c IS NOT NULL AND coalesce(metodo_obs, 2) = 2 "
            "AND valida > now() - make_interval(days => %s) AND modelo <> ALL(%s)", [lugar, VENTANA_DIAS, list(PSEUDO)]).fetchall()


def _media_ponderada(xs: list[tuple[float, float]]) -> tuple[float, float]:
    """(media, n efectivo) de [(valor, peso)]."""
    sw = sum(w for _, w in xs)
    if sw <= 0:
        return 0.0, 0.0
    return sum(v * w for v, w in xs) / sw, sw * sw / sum(w * w for _, w in xs)


def _contraer(media: float, neff: float, hacia: float) -> float:
    return hacia + (media - hacia) * neff / (neff + K_CONTRACCION)


def _hora(valida: datetime) -> int:
    h = valida.astimezone(timezone.utc).hour
    return min(HORAS, key=lambda x: min(abs(x - h), 24 - abs(x - h)))


def calcular(filas: list[dict], ahora: datetime | None = None) -> dict | None:
    """Sesgos por hora y pesos a partir de las comparaciones [{modelo, valida, e}]. None si no hay ningún modelo con datos suficientes."""
    ahora = ahora or datetime.now(timezone.utc)
    por_modelo: dict[str, list[tuple[datetime, float, float]]] = {}
    for f in filas:
        if f["e"] is None:
            continue
        edad = max(0.0, (ahora - f["valida"]).total_seconds() / 86400)
        por_modelo.setdefault(f["modelo"], []).append((f["valida"], float(f["e"]), 0.5 ** (edad / SEMIVIDA_DIAS)))
    sesgos: dict[str, dict[int, float]] = {}
    neffs: dict[str, float] = {}
    varianzas: dict[str, float] = {}
    for m, xs in por_modelo.items():
        global_, neff = _media_ponderada([(e, w) for _, e, w in xs])
        if neff < MIN_NEFF:
            continue
        g = _contraer(global_, neff, 0.0)
        por_hora = {}
        for h in HORAS:
            sub = [(e, w) for v, e, w in xs if _hora(v) == h]
            mh, nh = _media_ponderada(sub) if sub else (g, 0.0)
            por_hora[h] = max(-MAX_CORRECCION, min(MAX_CORRECCION, _contraer(mh, nh, g)))
        resid = [((e - por_hora[_hora(v)]) ** 2, w) for v, e, w in xs]
        var, _ = _media_ponderada(resid)
        sesgos[m] = {h: round(b, 2) for h, b in por_hora.items()}
        neffs[m] = round(neff, 1)
        varianzas[m] = max(VAR_MIN, var)
    if not sesgos:
        return None
    pesos = None
    if len(varianzas) >= 3:
        inv = {m: 1.0 / v for m, v in varianzas.items()}
        media_inv = sum(inv.values()) / len(inv)
        pesos = {m: round(min(PESO_MAX, max(PESO_MIN, x / media_inv)), 3) for m, x in inv.items()}
    return {"sesgos": sesgos, "neff": neffs, "error_tipico": {m: round(math.sqrt(v), 2) for m, v in varianzas.items()}, "pesos": pesos}


CONTROL_DIAS = 14
CONTROL_MIN_N = 16
CONTROL_MARGEN_C = 0.1
_control: dict[str, dict] = {}


def control(lugar: str) -> dict | None:
    """Autocomprobación: error medio de la previsión de Guilda frente a la media simple en las últimas CONTROL_DIAS (mismas horas).
    {"guilda", "media", "n", "pausado"} o None sin datos suficientes."""
    with pool().connection() as con:
        f = con.execute(
            "SELECT count(*) AS n, avg(abs(g.pred_c - g.obs_c)) AS guilda, avg(abs(m.pred_c - m.obs_c)) AS media FROM verif_pred g "
            "JOIN verif_pred m ON m.lugar = g.lugar AND m.lead_h = g.lead_h AND m.valida = g.valida AND m.modelo = 'media' "
            "WHERE g.lugar = %s AND g.modelo = 'guilda' AND g.obs_c IS NOT NULL AND m.obs_c IS NOT NULL AND g.valida > now() - make_interval(days => %s)",
            [lugar, CONTROL_DIAS]).fetchone()
    if not f or (f["n"] or 0) < CONTROL_MIN_N:
        return None
    return {"guilda": round(f["guilda"], 2), "media": round(f["media"], 2), "n": f["n"],
            "pausado": f["guilda"] > f["media"] + CONTROL_MARGEN_C}


def estado(lugar: str | None) -> dict | None:
    """Correcciones aprendidas para un lugar verificado (caché de 10 min), o None (sin datos, apagado o en pausa porque en las últimas
    semanas la previsión corregida ha acertado menos que la media simple: ver control)."""
    if not lugar or not activo():
        return None
    hit = _cache.get(lugar)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        out = calcular(_filas(lugar))
        ctl = control(lugar)
        _control[lugar] = ctl or {}
        if out and ctl:
            out["control"] = ctl
            if ctl["pausado"]:
                log.info("postproceso %s en pausa: Guilda %.2f °C frente a media simple %.2f °C (%s comparaciones)", lugar, ctl["guilda"], ctl["media"], ctl["n"])
                out = None
    except Exception as e:  # noqa: BLE001
        log.warning("postproceso %s: %s", lugar, e)
        out = None
    if len(_cache) > 100:
        _cache.clear()
    _cache[lugar] = (time.time(), out)
    return out


def sesgo_en(sesgos: dict[int, float], hora_utc: float) -> float:
    """Sesgo interpolado linealmente entre las horas de verificación (circular en el día)."""
    h = hora_utc % 24
    a = max(x for x in HORAS if x <= h)
    b = (a + 6) % 24
    f = (h - a) / 6
    return sesgos[a] * (1 - f) + sesgos[b] * f


def corregir(raw: dict, est: dict | None) -> dict:
    """Copia de la respuesta de Open-Meteo con la temperatura de cada modelo corregida de su sesgo. Sin `est`, la misma respuesta."""
    if not est:
        return raw
    out = copy.copy(raw)
    h = dict(raw["hourly"])
    off = timedelta(seconds=raw.get("utc_offset_seconds", 0))
    horas_utc = []
    for t in h.get("time", []):
        u = openmeteo.parse_time(t) - off
        horas_utc.append(u.hour + u.minute / 60)
    for modelo, serie in openmeteo._named_cols(raw["hourly"], "temperature_2m"):
        s = est["sesgos"].get(modelo)
        if not s:
            continue
        clave = "temperature_2m" if modelo == "best_match" else f"temperature_2m_{modelo}"
        h[clave] = [None if x is None else round(x - sesgo_en(s, horas_utc[i]), 2) if i < len(horas_utc) else x for i, x in enumerate(serie)]
    out["hourly"] = h
    return out


def resumen(est: dict | None) -> dict | None:
    """Lo que se enseña en la web y en el MCP: corrección media de cada modelo, su peso y cuántas comparaciones la sostienen."""
    if not est:
        return None
    modelos = []
    for m, s in est["sesgos"].items():
        modelos.append({"modelo": m, "etiqueta": openmeteo.MODEL_LABELS.get(m, m), "correccion_c": round(-sum(s.values()) / len(s), 1),
                        "correccion_por_hora_utc": {str(k): round(-v, 1) for k, v in s.items()}, "comparaciones": est["neff"][m],
                        "error_tipico_c": est["error_tipico"][m], "peso": (est["pesos"] or {}).get(m)})
    modelos.sort(key=lambda x: -(x["peso"] or 0))
    return {"aplicado": True, "variable": "temperatura", "modelos": modelos, "control": est.get("control"),
            "metodo": (f"Corrección del sesgo de cada modelo según la hora del día, aprendida de sus últimos {VENTANA_DIAS} días frente a estaciones "
                       f"de altitud parecida (lo reciente pesa más; con pocas comparaciones se corrige menos). La media pondera cada modelo por "
                       "lo poco que se equivoca una vez corregido.")}


def resumen_pausa(lugar: str | None) -> dict | None:
    """Si el postproceso de un lugar está en pausa por la autocomprobación, por qué (para la web)."""
    c = _control.get(lugar or "")
    if not c or not c.get("pausado"):
        return None
    return {"aplicado": False, "pausado": True, "control": c,
            "metodo": f"Corrección en pausa: en los últimos {CONTROL_DIAS} días la previsión corregida ({c['guilda']} °C de error medio) ha acertado "
                      f"menos que la media simple de los modelos ({c['media']} °C). Se reactiva sola cuando deja de ser así."}
