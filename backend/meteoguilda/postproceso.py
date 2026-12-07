"""Postproceso estadístico de la temperatura de los modelos en los lugares verificados (dic-2026).

Con lo que guarda la verificación (verif.py: previsto a 12 y 24 h frente a lo medido por estaciones de altitud parecida, reducido a la altitud
del lugar) se aprende, para cada modelo y lugar:

1. **Sesgo según la hora del día.** Error medio (previsto − medido) en las cuatro horas de verificación (00, 06, 12 y 18 UTC), con las
   comparaciones recientes pesando más (semivida de SEMIVIDA_DIAS) y **contracción bayesiana**: con pocas comparaciones la corrección se
   acerca a la del modelo en todo el día, y esta a cero. Entre esas horas se interpola. Corrección acotada a ±MAX_CORRECCION °C.
2. **Peso en la media.** El error que queda tras quitar el sesgo mide lo fiable que es cada modelo en el lugar: peso = 1/varianza de ese
   error (lo habitual al combinar estimaciones), relativo a la media y acotado a PESO_MIN–PESO_MAX para que ninguno mande ni desaparezca.

La CORRECCIÓN del sesgo es solo de la temperatura: el viento y la lluvia medidos dependen demasiado de dónde está la estación. Pero para el
viento y la lluvia sí se aprenden PESOS (pesos_variables): qué modelo acierta más en ese lugar. Un anemómetro mal expuesto hace que todos los
modelos parezcan pasarse lo mismo, así que para el viento el peso sale de la dispersión del error una vez quitado el sesgo propio de cada
modelo (lo que no explica la exposición de la estación); para la lluvia, de cuántas veces acierta si llueve o no (≥ 0,2 mm/h), suavizado.
Las cifras crudas de cada modelo siguen en la verificación, y la previsión combinada y corregida se verifica como un modelo más («Guilda»):
así se ve si de verdad mejora, también en viento y lluvia (control_variables pausa los pesos de la variable que empeore).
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


# ---------- pesos de viento y lluvia ----------
MIN_NEFF_VAR = 12.0         # comparaciones efectivas de un modelo para que cuente
PESO_VAR_MIN, PESO_VAR_MAX = 0.5, 2.0       # más estrecho que en temperatura: estas medidas son más ruidosas
VAR_VIENTO_MIN = 0.25       # (m/s)² de suelo
CONTROL_VAR = {"viento": 0.1, "lluvia": 0.01}   # Guilda se pausa si falla más que la media simple en esto (m/s de error; fracción de aciertos)
_cache_var: dict[str, tuple[float, dict | None]] = {}


def _filas_var(lugar: str) -> list[dict]:
    with pool().connection() as con:
        return con.execute(
            "SELECT modelo, valida, pred_viento - obs_viento AS ev, "
            "CASE WHEN pred_lluvia IS NULL OR obs_lluvia IS NULL THEN NULL ELSE ((pred_lluvia >= 0.2) <> (obs_lluvia >= 0.2))::int END AS fl "
            "FROM verif_pred WHERE lugar = %s AND coalesce(metodo_obs, 2) = 2 AND valida > now() - make_interval(days => %s) "
            "AND modelo <> ALL(%s) AND (obs_viento IS NOT NULL OR obs_lluvia IS NOT NULL)", [lugar, VENTANA_DIAS, list(PSEUDO)]).fetchall()


def _relativos(err: dict[str, float], lo: float, hi: float, potencia: float = 1.0) -> dict[str, float] | None:
    """Pesos relativos (inverso del error, normalizado a media 1 y acotado). None con menos de 3 modelos."""
    if len(err) < 3:
        return None
    inv = {m: (1.0 / e) ** potencia for m, e in err.items()}
    media = sum(inv.values()) / len(inv)
    return {m: round(min(hi, max(lo, x / media)), 3) for m, x in inv.items()}


def calcular_variables(filas: list[dict], ahora: datetime | None = None) -> dict:
    """{"viento": {modelo: peso} | None, "lluvia": {...} | None, "n": {...}} a partir de [{modelo, valida, ev, fl}]."""
    ahora = ahora or datetime.now(timezone.utc)
    viento: dict[str, list[tuple[float, float]]] = {}
    lluvia: dict[str, list[tuple[float, float]]] = {}
    for f in filas:
        w = 0.5 ** (max(0.0, (ahora - f["valida"]).total_seconds() / 86400) / SEMIVIDA_DIAS)
        if f.get("ev") is not None:
            viento.setdefault(f["modelo"], []).append((float(f["ev"]), w))
        if f.get("fl") is not None:
            lluvia.setdefault(f["modelo"], []).append((float(f["fl"]), w))
    var_v, tasa_l, n = {}, {}, {"viento": {}, "lluvia": {}}
    for m, xs in viento.items():
        media, neff = _media_ponderada(xs)
        if neff >= MIN_NEFF_VAR:
            v, _ = _media_ponderada([((e - media) ** 2, w) for e, w in xs])
            var_v[m] = max(VAR_VIENTO_MIN, v)
            n["viento"][m] = round(neff, 1)
    for m, xs in lluvia.items():
        sw = sum(w for _, w in xs)
        _, neff = _media_ponderada(xs)
        if neff >= MIN_NEFF_VAR:
            fallos = sum(e * w for e, w in xs)
            tasa_l[m] = (fallos + 1) / (sw + 2)                 # Laplace: sin fallos no da peso infinito
            n["lluvia"][m] = round(neff, 1)
    return {"viento": _relativos(var_v, PESO_VAR_MIN, PESO_VAR_MAX), "lluvia": _relativos(tasa_l, PESO_VAR_MIN, PESO_VAR_MAX), "n": n,
            "error_viento_ms": {m: round(math.sqrt(v), 2) for m, v in var_v.items()},
            "fallo_lluvia_pct": {m: round(100 * t) for m, t in tasa_l.items()}}


def _floats(fila: dict | None) -> dict | None:
    """avg() de Postgres sobre enteros o NUMERIC llega como Decimal, que no se suma con float: todo a float."""
    if not fila:
        return fila
    return {k: (float(v) if v is not None and not isinstance(v, (int, float, str, bool)) else v) for k, v in fila.items()}


def control_variables(lugar: str) -> dict:
    """Guilda frente a la media simple en viento (error medio, m/s) y lluvia (aciertos llueve/no llueve) en CONTROL_DIAS.
    {"viento": {guilda, media, n, pausado} | None, "lluvia": {...} | None}."""
    with pool().connection() as con:
        f = con.execute(
            "SELECT count(*) FILTER (WHERE g.obs_viento IS NOT NULL AND g.pred_viento IS NOT NULL AND m.pred_viento IS NOT NULL) AS nv, "
            "avg(abs(g.pred_viento - g.obs_viento)) AS gv, avg(abs(m.pred_viento - m.obs_viento)) AS mv, "
            "count(*) FILTER (WHERE g.obs_lluvia IS NOT NULL AND g.pred_lluvia IS NOT NULL AND m.pred_lluvia IS NOT NULL) AS nl, "
            "avg(((g.pred_lluvia >= 0.2) = (g.obs_lluvia >= 0.2))::int) AS gl, avg(((m.pred_lluvia >= 0.2) = (m.obs_lluvia >= 0.2))::int) AS ml "
            "FROM verif_pred g JOIN verif_pred m ON m.lugar = g.lugar AND m.lead_h = g.lead_h AND m.valida = g.valida AND m.modelo = 'media' "
            "WHERE g.lugar = %s AND g.modelo = 'guilda' AND g.valida > now() - make_interval(days => %s)", [lugar, CONTROL_DIAS]).fetchone()
    f = _floats(f)
    out: dict = {"viento": None, "lluvia": None}
    if f and (f["nv"] or 0) >= CONTROL_MIN_N and f["gv"] is not None:
        out["viento"] = {"guilda": round(f["gv"], 2), "media": round(f["mv"], 2), "n": f["nv"], "pausado": f["gv"] > f["mv"] + CONTROL_VAR["viento"]}
    if f and (f["nl"] or 0) >= CONTROL_MIN_N and f["gl"] is not None:
        out["lluvia"] = {"guilda": round(f["gl"], 3), "media": round(f["ml"], 3), "n": f["nl"], "pausado": f["gl"] < f["ml"] - CONTROL_VAR["lluvia"]}
    return out


def pesos_variables(lugar: str | None) -> dict | None:
    """Pesos de viento y lluvia aprendidos en un lugar verificado (caché de 10 min), sin los de la variable cuyo control esté en pausa.
    None si no hay ninguno (sin lugar, apagado o sin datos). Nunca lanza."""
    if not lugar or not activo():
        return None
    hit = _cache_var.get(lugar)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        out: dict | None = calcular_variables(_filas_var(lugar))
        ctl = control_variables(lugar)
        out["control"] = ctl
        for v in ("viento", "lluvia"):
            if (ctl.get(v) or {}).get("pausado"):
                out[v] = None
        if not out["viento"] and not out["lluvia"]:
            out = None
    except Exception as e:  # noqa: BLE001
        log.warning("postproceso.pesos_variables %s: %s", lugar, e)
        out = None
    if len(_cache_var) > 100:
        _cache_var.clear()
    _cache_var[lugar] = (time.time(), out)
    return out


def para_resumen(pv: dict | None) -> dict | None:
    """{"viento": {modelo: peso}, "lluvia": {...}} para openmeteo.summarize(pesos_var=…)."""
    if not pv:
        return None
    return {k: pv[k] for k in ("viento", "lluvia") if pv.get(k)} or None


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


def resumen_variables(pv: dict | None) -> dict | None:
    """Pesos de viento y lluvia para la web y el MCP: [{modelo, etiqueta, peso, error/fallo}] por variable y el control."""
    if not pv:
        return None
    out: dict = {"control": pv.get("control")}
    for v, extra, clave in (("viento", "error_viento_ms", "error_tipico_ms"), ("lluvia", "fallo_lluvia_pct", "fallo_pct")):
        if pv.get(v):
            out[v] = sorted(({"modelo": m, "etiqueta": openmeteo.MODEL_LABELS.get(m, m), "peso": w, clave: pv.get(extra, {}).get(m),
                              "comparaciones": pv["n"][v].get(m)} for m, w in pv[v].items()), key=lambda x: -x["peso"])
    out["metodo"] = ("Viento y lluvia: no se corrigen las cifras (dependen de dónde esté la estación), pero la media da más peso a los modelos que "
                     "más aciertan aquí: en viento, los que menos se dispersan una vez quitado su sesgo; en lluvia, los que más aciertan si llueve o no.")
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
