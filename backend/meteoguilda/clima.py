"""¿Es normal este tiempo? Lo de ahora frente al clima de referencia 1991-2020 (el periodo de la OMM) en ese punto.

Normales: del reanálisis ERA5 (Open-Meteo Archive, celdas de ~25 km), máximas, mínimas y lluvia diarias de 30 años. Para cada día del año,
la media y la dispersión de una ventana de ±7 días, la probabilidad de lluvia y los récords de ese día del calendario; y por meses, la lluvia y
la temperatura medias. Se calculan UNA vez por celda de 0,25° (se comparten entre personas y lugares cercanos) y se guardan en la base:
pedir 30 años pesa ≈ 780 consultas de Open-Meteo, así que se hacen en segundo plano, como mucho MAX_NUEVAS_DIA al día y solo con la cuota
holgada. Mientras tanto la API responde 202 «calculando».

Lo reciente (92 días y 7 de previsión) sale de la previsión de Open-Meteo con `past_days`, y la lluvia del año de ERA5 (caché de un día).
Orientativo: ERA5 es una celda de 25 km y no una estación; en costa y montaña puede diferir de lo medido. No se guarda nada de nadie."""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import db

log = logging.getLogger("meteoguilda.clima")
router = APIRouter()
ARCHIVO = "https://archive-api.open-meteo.com/v1/archive"
PREVISION = "https://api.open-meteo.com/v1/forecast"
PERIODO = (date(1991, 1, 1), date(2020, 12, 31))
VENTANA = 7
LLUVIA_DIA_MM = 1.0
MAX_NUEVAS_DIA = 3
CUOTA_MAX_PCT = 50
_en_curso: set[tuple] = set()
_recientes: dict[tuple, tuple[float, dict]] = {}
_anio: dict[tuple, tuple[float, dict]] = {}


def celda(lat: float, lon: float) -> tuple[float, float]:
    return round(round(lat * 4) / 4, 2), round(round(lon * 4) / 4, 2)


def _md(d: date) -> str:
    return d.strftime("%m-%d")


# ---------- normales (puras) ----------
def normales_de(diario: dict) -> dict:
    """De las series diarias de 30 años ({time, temperature_2m_max, temperature_2m_min, precipitation_sum}) a las normales compactas."""
    t = diario.get("time") or []
    tx, tn, pr = (diario.get(k) or [None] * len(t) for k in ("temperature_2m_max", "temperature_2m_min", "precipitation_sum"))
    por_md: dict[str, list[tuple[int, float | None, float | None, float | None]]] = defaultdict(list)
    por_mes: dict[tuple[int, int], list[tuple[float | None, float | None, float | None]]] = defaultdict(list)
    for s, a, b, c in zip(t, tx, tn, pr):
        d = date.fromisoformat(s)
        por_md[_md(d)].append((d.year, a, b, c))
        por_mes[(d.year, d.month)].append((a, b, c))
    anios = len({date.fromisoformat(s).year for s in t}) or 1
    dias = {}
    ref = date(2001, 1, 1)                                   # año no bisiesto: el 29-feb usa la ventana del 28
    claves = [_md(ref + timedelta(days=i)) for i in range(365)]
    for i, md in enumerate(claves):
        vent = [x for k in range(-VENTANA, VENTANA + 1) for x in por_md.get(claves[(i + k) % 365], [])]
        xs = [x[1] for x in vent if x[1] is not None]
        ns = [x[2] for x in vent if x[2] is not None]
        ps = [x[3] for x in vent if x[3] is not None]
        exacto = por_md.get(md, []) + (por_md.get("02-29", []) if md == "02-28" else [])
        rx = max(((x[1], x[0]) for x in exacto if x[1] is not None), default=(None, None))
        rn = min(((x[2], x[0]) for x in exacto if x[2] is not None), default=(None, None))
        rp = max(((x[3], x[0]) for x in exacto if x[3] is not None), default=(None, None))
        r1 = lambda v: round(v, 1) if v is not None else None  # noqa: E731
        dias[md] = [r1(statistics.fmean(xs)) if xs else None, r1(statistics.pstdev(xs)) if len(xs) > 1 else None,
                    r1(statistics.fmean(ns)) if ns else None, r1(statistics.pstdev(ns)) if len(ns) > 1 else None,
                    round(sum(p >= LLUVIA_DIA_MM for p in ps) / len(ps), 2) if ps else None, round(statistics.fmean(ps), 2) if ps else None,
                    r1(rx[0]), rx[1], r1(rn[0]), rn[1], r1(rp[0]), rp[1]]
    dias["02-29"] = dias["02-28"]
    meses = {}
    for m in range(1, 13):
        filas = [v for (a, mm), vs in por_mes.items() if mm == m for v in vs]
        tot = [sum(v[2] or 0 for v in vs) for (a, mm), vs in por_mes.items() if mm == m]
        medias = [(v[0] + v[1]) / 2 for v in filas if v[0] is not None and v[1] is not None]
        meses[f"{m:02d}"] = [round(statistics.fmean(tot), 1) if tot else None, round(statistics.fmean(medias), 1) if medias else None]
    anual = sum((v[0] or 0) for v in meses.values())
    return {"dias": dias, "meses": meses, "lluvia_anual_mm": round(anual), "anios": anios,
            "periodo": f"{PERIODO[0].year}–{PERIODO[1].year}", "fuente": "ERA5 (Copernicus) vía Open-Meteo, celda de ~25 km"}


def dia(n: dict, d: date) -> dict:
    v = n["dias"][_md(d)]
    return {"tmax": v[0], "tmax_sd": v[1], "tmin": v[2], "tmin_sd": v[3], "prob_lluvia": v[4], "lluvia_media_mm": v[5],
            "record_max": {"c": v[6], "anio": v[7]}, "record_min": {"c": v[8], "anio": v[9]}, "record_lluvia": {"mm": v[10], "anio": v[11]}}


def categoria(anom: float | None, sd: float | None) -> str:
    if anom is None:
        return "sin dato"
    z = anom / sd if sd else anom / 2.5
    if z >= 2:
        return "excepcionalmente cálido"
    if z >= 1:
        return "mucho más cálido de lo normal"
    if z >= 0.5:
        return "más cálido de lo normal"
    if z <= -2:
        return "excepcionalmente frío"
    if z <= -1:
        return "mucho más frío de lo normal"
    if z <= -0.5:
        return "más frío de lo normal"
    return "normal para la época"


# ---------- anomalías (puras) ----------
def _serie(rec: dict) -> list[tuple[date, float | None, float | None, float | None]]:
    d = rec.get("daily") or {}
    t = d.get("time") or []
    g = lambda k: d.get(k) or [None] * len(t)  # noqa: E731
    return [(date.fromisoformat(s), a, b, c) for s, a, b, c in zip(t, g("temperature_2m_max"), g("temperature_2m_min"), g("precipitation_sum"))]


def anomalia(n: dict, reciente: dict, anio: dict | None, hoy: date) -> dict:
    serie = _serie(reciente)
    pasado = [x for x in serie if x[0] < hoy]
    futuro = [x for x in serie if x[0] >= hoy]

    def resumen(filas):
        an, pr, pr_n, dl = [], 0.0, 0.0, 0
        for d0, a, b, c in filas:
            nd = dia(n, d0)
            if a is not None and b is not None and nd["tmax"] is not None and nd["tmin"] is not None:
                an.append((a + b) / 2 - (nd["tmax"] + nd["tmin"]) / 2)
            pr += c or 0
            pr_n += nd["lluvia_media_mm"] or 0
            dl += (c or 0) >= LLUVIA_DIA_MM
        return {"dias": len(filas), "anomalia_c": round(statistics.fmean(an), 1) if an else None, "lluvia_mm": round(pr, 1),
                "lluvia_normal_mm": round(pr_n, 1), "lluvia_pct_normal": round(100 * pr / pr_n) if pr_n >= 1 else None, "dias_de_lluvia": dl}

    h = next((x for x in futuro if x[0] == hoy), None)
    nh = dia(n, hoy)
    hoy_out = None
    if h:
        anom = round(h[1] - nh["tmax"], 1) if h[1] is not None and nh["tmax"] is not None else None
        rec = nh["record_max"]
        hoy_out = {"fecha": hoy.isoformat(), "tmax_c": h[1], "tmin_c": h[2], "normal_tmax_c": nh["tmax"], "normal_tmin_c": nh["tmin"], "anomalia_tmax_c": anom,
                   "categoria": categoria(anom, nh["tmax_sd"]), "record_max": rec, "record_min": nh["record_min"],
                   "bate_record": bool(h[1] is not None and rec["c"] is not None and h[1] > rec["c"]),
                   "bate_record_frio": bool(h[2] is not None and nh["record_min"]["c"] is not None and h[2] < nh["record_min"]["c"])}
    proximos = []
    for d0, a, b, c in futuro[:7]:
        nd = dia(n, d0)
        an = round(a - nd["tmax"], 1) if a is not None and nd["tmax"] is not None else None
        proximos.append({"fecha": d0.isoformat(), "tmax_c": a, "tmin_c": b, "lluvia_mm": c, "normal_tmax_c": nd["tmax"], "normal_tmin_c": nd["tmin"],
                         "anomalia_tmax_c": an, "categoria": categoria(an, nd["tmax_sd"])})
    ult30 = resumen(pasado[-30:])
    mes = resumen([x for x in pasado if x[0].month == hoy.month and x[0].year == hoy.year])
    seca = 0
    for d0, a, b, c in reversed(pasado):
        if c is None or c >= LLUVIA_DIA_MM:
            break
        seca += 1
    anual = None
    if anio is not None or pasado:
        vistos = {x[0]: x[3] for x in _serie(anio or {}) if x[0].year == hoy.year and x[0] < hoy}
        vistos.update({x[0]: x[3] for x in pasado if x[0].year == hoy.year})
        tot = sum(v or 0 for v in vistos.values())
        normal = sum(dia(n, date(hoy.year, 1, 1) + timedelta(days=i))["lluvia_media_mm"] or 0 for i in range((hoy - date(hoy.year, 1, 1)).days))
        completos = len(vistos) >= (hoy - date(hoy.year, 1, 1)).days - 2
        anual = {"lluvia_mm": round(tot, 1), "lluvia_normal_mm": round(normal, 1), "lluvia_pct_normal": round(100 * tot / normal) if normal >= 1 and completos else None,
                 "completo": completos}
    r = {"hoy": hoy_out, "proximos": proximos, "ultimos_30": ult30, "mes": mes, "anio": anual,
         "racha_seca_dias": seca, "racha_seca_completa": seca < len(pasado),
         "normales_mes": {"lluvia_mm": n["meses"][f"{hoy.month:02d}"][0], "temp_media_c": n["meses"][f"{hoy.month:02d}"][1]},
         "periodo": n["periodo"], "fuente": n["fuente"]}
    r["frase"] = frase(r, hoy)
    r["nota"] = ("Comparado con 1991–2020 en la celda de ERA5 (~25 km) que contiene el punto: es un reanálisis, no una estación. "
                 "Los últimos días salen de la previsión (análisis de modelos) y pueden cambiar un poco.")
    return r


MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def frase(r: dict, hoy: date) -> str:
    p = []
    h = r.get("hoy")
    if h and h.get("anomalia_tmax_c") is not None:
        signo = "+" if h["anomalia_tmax_c"] > 0 else ""
        p.append(f"Hoy, máxima de {h['tmax_c']:.0f} °C: {h['categoria']} ({signo}{h['anomalia_tmax_c']:.1f} °C sobre la normal de {h['normal_tmax_c']:.0f} °C).")
        if h["bate_record"]:
            p.append(f"Superaría el récord del día ({h['record_max']['c']:.1f} °C en {h['record_max']['anio']}).")
    m = r["mes"]
    if m["dias"] >= 5 and m["anomalia_c"] is not None:
        p.append(f"{MESES[hoy.month - 1].capitalize()} va {abs(m['anomalia_c']):.1f} °C {'más cálido' if m['anomalia_c'] >= 0 else 'más frío'} de lo normal"
                 + (f" y con el {m['lluvia_pct_normal']} % de su lluvia normal hasta hoy" if m["lluvia_pct_normal"] is not None else "") + ".")
    if r["racha_seca_dias"] >= 10:
        p.append(f"Lleva {r['racha_seca_dias']} días seguidos sin llover (≥ 1 mm).")
    a = r.get("anio")
    if a and a.get("lluvia_pct_normal") is not None:
        p.append(f"En lo que va de año ha llovido el {a['lluvia_pct_normal']} % de lo normal ({a['lluvia_mm']:.0f} de {a['lluvia_normal_mm']:.0f} mm).")
    return " ".join(p) or "Sin datos suficientes para comparar con lo normal."


# ---------- almacenamiento y descargas ----------
def guardadas(lat: float, lon: float) -> dict | None:
    la, lo = celda(lat, lon)
    with db.pool().connection() as con:
        f = con.execute("SELECT datos FROM clima_normales WHERE lat = %s AND lon = %s", [la, lo]).fetchone()
    return f["datos"] if f else None


def _guardar(lat: float, lon: float, n: dict) -> None:
    la, lo = celda(lat, lon)
    with db.pool().connection() as con:
        con.execute("INSERT INTO clima_normales (lat, lon, datos) VALUES (%s, %s, %s) ON CONFLICT (lat, lon) DO UPDATE SET datos = EXCLUDED.datos, creada = now()",
                    [la, lo, json.dumps(n)])


def nuevas_hoy() -> int:
    with db.pool().connection() as con:
        return con.execute("SELECT count(*) AS n FROM clima_normales WHERE creada > now() - interval '1 day'").fetchone()["n"]


def puede_calcular(cuota_estado=None) -> tuple[bool, str | None]:
    if nuevas_hoy() >= MAX_NUEVAS_DIA:
        return False, "Hoy ya se han calculado las normales de varios lugares nuevos (pesan mucho): este se calcula mañana."
    if cuota_estado is not None:
        est = cuota_estado()
        if est.get("frenado") or (est.get("porcentaje", {}).get("dia") or 0) >= CUOTA_MAX_PCT:
            return False, "La fuente de datos va justa de cuota: las normales de este lugar se calcularán más tarde."
    return True, None


async def descargar_normales(http: httpx.AsyncClient, lat: float, lon: float) -> dict:
    la, lo = celda(lat, lon)
    r = await http.get(ARCHIVO, params={"latitude": la, "longitude": lo, "start_date": PERIODO[0].isoformat(), "end_date": PERIODO[1].isoformat(),
                                        "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum", "timezone": "auto"}, timeout=120)
    r.raise_for_status()
    d = r.json()
    n = normales_de(d.get("daily") or {})
    n["elevacion_celda_m"] = d.get("elevation")
    return n


async def _calcular_en_segundo_plano(http: httpx.AsyncClient, lat: float, lon: float) -> None:
    k = celda(lat, lon)
    try:
        n = await descargar_normales(http, lat, lon)
        await asyncio.to_thread(_guardar, lat, lon, n)
        log.info("normales 1991-2020 calculadas en %s", k)
    except Exception as e:  # noqa: BLE001
        log.warning("normales %s: %s", k, e)
    finally:
        _en_curso.discard(k)


async def reciente(http: httpx.AsyncClient, lat: float, lon: float) -> dict:
    k = (round(lat, 2), round(lon, 2))
    hit = _recientes.get(k)
    if hit and time.time() - hit[0] < 3 * 3600:
        return hit[1]
    r = await http.get(PREVISION, params={"latitude": lat, "longitude": lon, "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
                                          "past_days": 92, "forecast_days": 7, "timezone": "auto"})
    r.raise_for_status()
    d = r.json()
    _recientes[k] = (time.time(), d)
    if len(_recientes) > 500:
        _recientes.pop(next(iter(_recientes)))
    return d


async def lluvia_del_anio(http: httpx.AsyncClient, lat: float, lon: float, hoy: date) -> dict | None:
    """ERA5 del 1 de enero hasta hace 92 días (lo demás viene en `reciente`); None si no hace falta o falla."""
    hasta = hoy - timedelta(days=92)
    if hasta < date(hoy.year, 1, 1):
        return None
    k = (*celda(lat, lon), hoy.isoformat())
    hit = _anio.get(k)
    if hit:
        return hit[1]
    try:
        r = await http.get(ARCHIVO, params={"latitude": k[0], "longitude": k[1], "start_date": f"{hoy.year}-01-01", "end_date": hasta.isoformat(),
                                            "daily": "precipitation_sum", "timezone": "auto"})
        r.raise_for_status()
        d = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    _anio[k] = (time.time(), d)
    if len(_anio) > 300:
        _anio.pop(next(iter(_anio)))
    return d


def _hoy_local(rec: dict) -> date:
    return (datetime.now(timezone.utc) + timedelta(seconds=rec.get("utc_offset_seconds") or 0)).date()


async def normales_o_202(request: Request, lat: float, lon: float) -> dict | JSONResponse:
    n = await asyncio.to_thread(guardadas, lat, lon)
    if n:
        return n
    k = celda(lat, lon)
    if k in _en_curso:
        return JSONResponse({"pendiente": True, "mensaje": "Calculando las normales 1991–2020 de este lugar (30 años de datos): vuelve en un par de minutos."}, 202)
    from .cuota import cuota
    ok, motivo = await asyncio.to_thread(puede_calcular, cuota.estado)
    if not ok:
        return JSONResponse({"pendiente": True, "mensaje": motivo}, 202)
    _en_curso.add(k)
    asyncio.create_task(_calcular_en_segundo_plano(request.app.state.http, lat, lon))
    return JSONResponse({"pendiente": True, "mensaje": "Calculando las normales 1991–2020 de este lugar (30 años de datos): vuelve en un par de minutos."}, 202)


# ---------- API ----------
@router.get("/api/clima/anomalia")
async def anomalia_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    """¿Es normal? Hoy y los próximos 7 días frente a 1991-2020 (máxima, mínima, récords del día), los últimos 30 días y el mes (anomalía de
    temperatura y % de lluvia normal), la racha sin llover y la lluvia del año. 202 mientras se calculan las normales del lugar."""
    from .main import limit
    limit(request, "point")
    n = await normales_o_202(request, lat, lon)
    if isinstance(n, JSONResponse):
        return n
    http = request.app.state.http
    try:
        rec = await reciente(http, lat, lon)
    except httpx.HTTPError as e:
        raise HTTPException(502, "Fuente de modelos no disponible") from e
    hoy = _hoy_local(rec)
    anio = await lluvia_del_anio(http, lat, lon, hoy)
    return {"ubicacion": {"lat": lat, "lon": lon, "celda": celda(lat, lon), "elevacion_celda_m": n.get("elevacion_celda_m")}, **anomalia(n, rec, anio, hoy)}


@router.get("/api/clima/dia")
async def dia_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), fecha: str = Query(..., max_length=10)):
    """Normales y récords (1991-2020) de un día del calendario (`fecha` AAAA-MM-DD o MM-DD) en ese punto: máxima y mínima medias, su dispersión,
    probabilidad de lluvia y los récords con su año."""
    from .main import limit
    limit(request, "point")
    try:
        d = date.fromisoformat(fecha) if len(fecha) == 10 else date(2000, int(fecha[:2]), int(fecha[3:5]))
    except (ValueError, IndexError) as e:
        raise HTTPException(422, "Fecha no válida: AAAA-MM-DD o MM-DD") from e
    n = await normales_o_202(request, lat, lon)
    if isinstance(n, JSONResponse):
        return n
    return {"fecha": fecha, "dia_del_calendario": _md(d), **dia(n, d), "mes": {"lluvia_mm": n["meses"][f"{d.month:02d}"][0], "temp_media_c": n["meses"][f"{d.month:02d}"][1]},
            "lluvia_anual_mm": n["lluvia_anual_mm"], "periodo": n["periodo"], "fuente": n["fuente"]}
