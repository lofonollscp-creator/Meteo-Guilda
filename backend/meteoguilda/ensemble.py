"""Previsión probabilista con los conjuntos (ensembles) de Open-Meteo (dic-2026).

Un conjunto es el mismo modelo lanzado decenas de veces con condiciones iniciales ligeramente distintas: la proporción de miembros que dan
lluvia es una probabilidad real, no la opinión de la mayoría de 8 modelos. Se usan tres centros (122 miembros):
ECMWF IFS 0,25° (51), DWD ICON (40) y NOAA GEFS 0,25° (31), con temperatura, lluvia y rachas, 5 días.

- Cada centro pesa lo mismo (cada miembro de GEFS no vale más que uno de ECMWF por ser menos): la probabilidad es la media de las
  probabilidades de cada centro.
- La temperatura de los miembros se corrige con el sesgo aprendido para el modelo determinista del mismo centro (postproceso.py) en los
  lugares verificados.
- Percentiles 10/50/90 (temperatura y racha), probabilidad de lluvia (≥ 0,2 mm y ≥ 2 mm en el tramo de 3 h) y de rachas ≥ 50 y ≥ 70 km/h,
  y por día: probabilidad de ≥ 1 mm y ≥ 10 mm, máxima y mínima en percentiles.
Coste: Open-Meteo cuenta ≈ 1 consulta por cada 10 miembros (≈ 12 por lugar), así que se guarda 3 h y en los lugares que no son
principales solo se pide con la cuota holgada (ver cuota.py). Nunca lanza hacia fuera: sin datos devuelve None."""
from __future__ import annotations

import asyncio
import logging
import re
import statistics
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import httpx

from . import openmeteo, postproceso

log = logging.getLogger("meteoguilda.ensemble")
URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
MODELOS = ["ecmwf_ifs025", "icon_seamless", "gfs025"]
CENTRO = {"ecmwf": ("ECMWF IFS", "ecmwf_ifs025"), "icon": ("DWD ICON", "icon_seamless"), "gefs": ("NOAA GEFS", "gfs_seamless")}
VARS = ("temperature_2m", "precipitation", "wind_gusts_10m")
DIAS = 5
PASO_H = 3
TTL = 3 * 3600
CUOTA_LIBRE_MAX_PCT = 50          # en puntos que no son lugares principales ni verificados, solo si el día va por debajo de este %
UMBRAL_LLUVIA = (0.2, 2.0)        # mm en el tramo de 3 h
UMBRAL_LLUVIA_DIA = (1.0, 10.0)   # mm en el día
UMBRAL_RACHA = (50, 70)           # km/h
_RE = re.compile(r"^(temperature_2m|precipitation|wind_gusts_10m)(?:_member(\d+))?_(.+)$")
_cache: dict[tuple, tuple[float, dict | None]] = {}
_raw: dict[tuple, tuple[float, dict]] = {}          # respuesta cruda de los lugares verificados (para registrar sin volver a consultar)
_locks: dict[tuple, asyncio.Lock] = defaultdict(asyncio.Lock)


def _centro(modelo: str) -> str | None:
    m = modelo.lower()
    return "ecmwf" if "ecmwf" in m else "icon" if "icon" in m else "gefs" if ("gefs" in m or "gfs" in m) else None


def miembros(raw: dict) -> dict[str, dict[str, list[list]]]:
    """{variable: {centro: [serie de cada miembro]}} (el miembro de control cuenta como uno más)."""
    out: dict[str, dict[str, list[list]]] = {v: defaultdict(list) for v in VARS}
    for k, serie in raw.get("hourly", {}).items():
        m = _RE.match(k)
        if not m:
            continue
        c = _centro(m.group(3))
        if c and any(x is not None for x in serie):
            out[m.group(1)][c].append(serie)
    return {v: dict(cs) for v, cs in out.items()}


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    if len(xs) == 1:
        return xs[0]
    i = q * (len(xs) - 1)
    a = int(i)
    b = min(a + 1, len(xs) - 1)
    return xs[a] + (xs[b] - xs[a]) * (i - a)


def _prob(por_centro: dict[str, list[float]], cond) -> float | None:
    """Media entre centros de la fracción de miembros que cumplen `cond`."""
    ps = [sum(1 for x in xs if cond(x)) / len(xs) for xs in por_centro.values() if xs]
    return round(100 * statistics.fmean(ps)) if ps else None


def _mezcla(por_centro: dict[str, list[float]]) -> list[float]:
    """Todos los miembros, replicando los de los centros con menos para que cada centro pese igual en los percentiles."""
    n = max((len(xs) for xs in por_centro.values()), default=0)
    out: list[float] = []
    for xs in por_centro.values():
        if xs:
            out += [xs[i % len(xs)] for i in range(n)]
    return out


def resumir(raw: dict, sesgos: dict | None = None, ahora: datetime | None = None) -> dict | None:
    """Tramos de 3 h y días a partir de la respuesta del conjunto. `sesgos`: estado de postproceso del lugar (o None)."""
    mb = miembros(raw)
    if not any(mb[v] for v in VARS):
        return None
    times = raw["hourly"]["time"]
    off = timedelta(seconds=raw.get("utc_offset_seconds", 0))
    k0 = openmeteo._start_index(raw, ahora)
    horas_utc = [((openmeteo.parse_time(t) - off).hour) for t in times]
    corr = {}
    if sesgos:
        for c, (_, base) in CENTRO.items():
            s = sesgos.get("sesgos", {}).get(base)
            if s:
                corr[c] = s

    def valor(var: str, c: str, serie: list, i: int) -> float | None:
        x = serie[i] if i < len(serie) else None
        if x is None:
            return None
        if var == "temperature_2m" and c in corr:
            return x - postproceso.sesgo_en(corr[c], horas_utc[i])
        if var == "wind_gusts_10m":
            return x * 3.6
        return x

    pasos = []
    for i in range(k0, len(times), PASO_H):
        r: dict = {"time": times[i]}
        rango = range(i, min(i + PASO_H, len(times)))
        t = {c: [v for s in ss if (v := valor("temperature_2m", c, s, i)) is not None] for c, ss in mb["temperature_2m"].items()}
        lluvia = {c: [sum(valor("precipitation", c, s, j) or 0 for j in rango) for s in ss] for c, ss in mb["precipitation"].items()}
        racha = {c: [max((valor("wind_gusts_10m", c, s, j) or 0) for j in rango) for s in ss] for c, ss in mb["wind_gusts_10m"].items()}
        todos_t = _mezcla(t)
        if todos_t:
            r["temp"] = {"p10": round(_pct(todos_t, .1), 1), "p50": round(_pct(todos_t, .5), 1), "p90": round(_pct(todos_t, .9), 1)}
        if any(lluvia.values()):
            r["lluvia"] = {"p_02": _prob(lluvia, lambda x: x >= UMBRAL_LLUVIA[0]), "p_2": _prob(lluvia, lambda x: x >= UMBRAL_LLUVIA[1]),
                           "p90_mm": round(_pct(_mezcla(lluvia), .9), 1)}
        if any(racha.values()):
            m = _mezcla(racha)
            r["racha"] = {"p50": round(_pct(m, .5)), "p90": round(_pct(m, .9)), "p_50": _prob(racha, lambda x: x >= UMBRAL_RACHA[0]),
                          "p_70": _prob(racha, lambda x: x >= UMBRAL_RACHA[1])}
        pasos.append(r)

    dias = []
    por_dia: dict[str, list[int]] = defaultdict(list)
    for i in range(k0, len(times)):
        por_dia[times[i][:10]].append(i)
    for fecha, idx in por_dia.items():
        if len(idx) < 12:                 # día casi acabado o incompleto: sus cifras engañarían
            continue
        tot = {c: [sum(valor("precipitation", c, s, j) or 0 for j in idx) for s in ss] for c, ss in mb["precipitation"].items()}
        tmax = {c: [max(v for j in idx if (v := valor("temperature_2m", c, s, j)) is not None) for s in ss
                    if any(valor("temperature_2m", c, s, j) is not None for j in idx)] for c, ss in mb["temperature_2m"].items()}
        tmin = {c: [min(v for j in idx if (v := valor("temperature_2m", c, s, j)) is not None) for s in ss
                    if any(valor("temperature_2m", c, s, j) is not None for j in idx)] for c, ss in mb["temperature_2m"].items()}
        d: dict = {"fecha": fecha}
        if any(tot.values()):
            d["lluvia"] = {"p_1": _prob(tot, lambda x: x >= UMBRAL_LLUVIA_DIA[0]), "p_10": _prob(tot, lambda x: x >= UMBRAL_LLUVIA_DIA[1]),
                           "p50_mm": round(_pct(_mezcla(tot), .5), 1), "p90_mm": round(_pct(_mezcla(tot), .9), 1)}
        for nombre, x in (("tmax", tmax), ("tmin", tmin)):
            m = _mezcla(x)
            if m:
                d[nombre] = {"p10": round(_pct(m, .1), 1), "p50": round(_pct(m, .5), 1), "p90": round(_pct(m, .9), 1)}
        dias.append(d)
    n = {c: len(ss) for c, ss in mb["temperature_2m"].items()}
    return {"pasos": pasos, "dias": dias, "miembros": sum(n.values()),
            "centros": [{"centro": CENTRO[c][0], "miembros": k} for c, k in n.items()], "corregido": bool(corr),
            "umbrales": {"lluvia_tramo_mm": UMBRAL_LLUVIA, "lluvia_dia_mm": UMBRAL_LLUVIA_DIA, "racha_kmh": UMBRAL_RACHA},
            "metodo": ("Conjuntos de ECMWF, DWD ICON y NOAA GEFS: cada centro lanza su modelo decenas de veces con condiciones de partida algo "
                       "distintas. Probabilidad = proporción de miembros que lo cumplen (cada centro pesa igual). P10 y P90: 8 de cada 10 "
                       "escenarios quedan entre esos valores." + (" Temperatura corregida del sesgo local de cada centro." if corr else ""))}


async def obtener(http: httpx.AsyncClient, lat: float, lon: float, lugar: str | None, cuota_estado=None, forzar: bool = False) -> dict | None:
    """Resumen probabilista de un punto (caché de 3 h). En puntos sin `lugar` (ni principal ni verificado), solo con la cuota holgada."""
    k = (round(lat, 2), round(lon, 2))
    async with _locks[k]:
        hit = _cache.get(k)
        if hit and not forzar and time.time() - hit[0] < TTL:
            return hit[1]
        if not lugar and cuota_estado is not None:
            est = cuota_estado()
            if est.get("frenado") or (est.get("porcentaje", {}).get("dia") or 0) >= CUOTA_LIBRE_MAX_PCT:
                return hit[1] if hit else None
        try:
            r = await http.get(URL, params={"latitude": lat, "longitude": lon, "hourly": ",".join(VARS), "models": ",".join(MODELOS),
                                            "forecast_days": DIAS, "timezone": "auto", "wind_speed_unit": "ms"}, timeout=40)
            r.raise_for_status()
            raw = r.json()
        except Exception as e:  # noqa: BLE001
            log.warning("conjunto %s: %s %s", k, type(e).__name__, e)
            return hit[1] if hit else None
        sesgos = await asyncio.to_thread(postproceso.estado, lugar) if lugar else None
        out = resumir(raw, sesgos)
        if out is not None:
            out["generado"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        if len(_cache) > 200:
            _cache.pop(next(iter(_cache)))
        _cache[k] = (time.time(), out)
        if lugar:
            if len(_raw) > 60:
                _raw.pop(next(iter(_raw)))
            _raw[k] = (time.time(), raw)
        return out


# ---------- verificación (como un «modelo» más: «conjunto») ----------
def en_hora(raw: dict, i: int, sesgos: dict | None) -> dict | None:
    """Mediana de temperatura (corregida), mediana de lluvia en la hora y probabilidad de ≥ 0,2 mm en la hora i."""
    mb = miembros(raw)
    off = timedelta(seconds=raw.get("utc_offset_seconds", 0))
    hora = (openmeteo.parse_time(raw["hourly"]["time"][i]) - off).hour
    t: dict[str, list[float]] = {}
    for c, ss in mb["temperature_2m"].items():
        s = (sesgos or {}).get("sesgos", {}).get(CENTRO[c][1])
        t[c] = [x[i] - (postproceso.sesgo_en(s, hora) if s else 0) for x in ss if i < len(x) and x[i] is not None]
    ll = {c: [x[i] for x in ss if i < len(x) and x[i] is not None] for c, ss in mb["precipitation"].items()}
    todos = _mezcla(t)
    if not todos:
        return None
    return {"temp": round(_pct(todos, .5), 2), "lluvia": round(_pct(_mezcla(ll), .5), 2) if any(ll.values()) else None,
            "prob_lluvia": _prob(ll, lambda x: x >= 0.2) if any(ll.values()) else None}


def registrar(lugar: str, lat: float, lon: float, ahora: datetime | None = None) -> int:
    """A las horas de registro de la verificación, guarda lo que dice el conjunto (de la caché, sin consultar) a 12 y 24 h como modelo
    «conjunto»: mediana de temperatura, de lluvia y probabilidad de lluvia (para la puntuación de Brier)."""
    from . import verif
    from .db import pool
    ahora = ahora or datetime.now(timezone.utc)
    if ahora.hour not in verif.HORAS_REGISTRO:
        return 0
    hit = _raw.get((round(lat, 2), round(lon, 2)))
    if not hit or time.time() - hit[0] > TTL + 1800:
        return 0
    raw, sesgos = hit[1], postproceso.estado(lugar)
    off = timedelta(seconds=raw.get("utc_offset_seconds", 0))
    i0 = openmeteo._start_index(raw, ahora)
    n = 0
    try:
        with pool().connection() as con:
            for lead in verif.LEADS:
                i = i0 + lead
                if i >= len(raw["hourly"]["time"]):
                    continue
                e = en_hora(raw, i, sesgos)
                if not e:
                    continue
                valida = (openmeteo.parse_time(raw["hourly"]["time"][i]) - off).replace(tzinfo=timezone.utc)
                con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, pred_lluvia, prob_lluvia) VALUES (%s, 'conjunto', %s, %s, %s, %s, %s) "
                            "ON CONFLICT DO NOTHING", [lugar, lead, valida, e["temp"], e["lluvia"], e["prob_lluvia"]])
                n += 1
    except Exception as ex:  # noqa: BLE001
        log.warning("conjunto: registrar %s: %s", lugar, ex)
        return 0
    return n
