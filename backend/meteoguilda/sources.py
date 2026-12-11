"""Observaciones reales de fuentes abiertas SIN clave, además de las balizas APRS:
- METAR de aeropuertos (aviationweather.gov, NOAA) — todo el mundo.
- XEMA del Servei Meteorològic de Catalunya (datos abiertos de Transparència Catalunya) — Cataluña.
Cada lectura sale con el mismo formato que las balizas (id, dist_km, temp_c, viento_kmh…) más `fuente`, `nombre` y `hora` (UTC, ISO).
Las funciones nunca lanzan: ante cualquier fallo de la fuente devuelven [] (el pronóstico no depende de ellas)."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("sources")
METAR_URL = "https://aviationweather.gov/api/data/metar"
XEMA = "https://analisi.transparenciacatalunya.cat/resource"
UA = {"User-Agent": "MeteoGuilda/1.0 (+https://radio.guildawork.com)"}
TTL = 600
_cache: dict[tuple, tuple[float, list]] = {}
_xema_meta: tuple[float, list[dict]] = (0, [])
# Últimas lecturas de TODAS las estaciones XEMA en una sola consulta (≈ 2-3 s), renovada en segundo plano: así «ahora» y la previsión no
# esperan a Transparència Catalunya en cada punto. Lecturas por (estación, variable): [(hora ISO UTC, valor)].
VIVAS_TTL, VIVAS_MAX = 600, 3600
_vivas: tuple[float, dict[tuple[str, str], list[tuple[str, float]]]] = (0, {})
_vivas_tarea: asyncio.Task | None = None
_VARS = "'30','31','32','33','34','35','50'"


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def _rh(t: float | None, td: float | None) -> int | None:
    """Humedad relativa (%) a partir de temperatura y punto de rocío (Magnus)."""
    if t is None or td is None:
        return None
    f = lambda x: math.exp(17.625 * x / (243.04 + x))  # noqa: E731
    return max(0, min(100, round(100 * f(td) / f(t))))


ALT_MAX_M = 350          # verificación: solo estaciones a menos de esta diferencia de altitud con el lugar (las de cumbre o de fondo de valle no lo representan)


def representativa(alt: float | None, alt_ref: float | None) -> bool:
    return alt_ref is None or alt is None or abs(alt - alt_ref) <= ALT_MAX_M


def _mas_cercana(lecturas: list[tuple[str, float]], objetivo: datetime) -> tuple[str, float] | None:
    """La lectura (hora ISO sin zona, UTC; valor) más próxima a `objetivo`."""
    if not lecturas:
        return None
    return min(lecturas, key=lambda x: abs((datetime.fromisoformat(x[0][:19]).replace(tzinfo=timezone.utc) - objetivo).total_seconds()))


async def metar_near(http: httpx.AsyncClient, lat: float, lon: float, km: float = 60, alt_ref: float | None = None,
                     hacia: datetime | None = None) -> list[dict]:
    """METAR de los aeropuertos cercanos. `hacia` (UTC): el parte más próximo a esa hora (archivo de unos 15 días) en lugar del último.
    `alt_ref`: solo aeropuertos a ≤ ALT_MAX_M de esa altitud."""
    key = ("metar", round(lat, 1), round(lon, 1), round(km), hacia.isoformat() if hacia else None)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return _filter(hit[1], lat, lon, km, alt_ref)
    d = km / 111.0
    dlon = d / max(math.cos(math.radians(lat)), 0.2)
    params = {"bbox": f"{lat - d:.3f},{lon - dlon:.3f},{lat + d:.3f},{lon + dlon:.3f}", "format": "json"}
    if hacia:
        params |= {"date": (hacia + timedelta(minutes=40)).astimezone(timezone.utc).strftime("%Y%m%d_%H%M"), "hours": 2}
    try:
        r = await http.get(METAR_URL, params=params, headers=UA, timeout=8)
        r.raise_for_status()
        rows = r.json() if r.content else []
    except Exception as e:  # noqa: BLE001
        log.warning("METAR: %s %s", type(e).__name__, e)
        return []
    por_id: dict[str, list[dict]] = {}
    for m in rows:
        if m.get("lat") is None or m.get("temp") is None or not m.get("reportTime"):
            continue
        por_id.setdefault(m["icaoId"], []).append(m)
    out = []
    objetivo = hacia or datetime.now(timezone.utc)
    for partes in por_id.values():
        m = min(partes, key=lambda x: abs((datetime.fromisoformat(x["reportTime"][:19]).replace(tzinfo=timezone.utc) - objetivo).total_seconds()))
        out.append({"id": m["icaoId"], "nombre": (m.get("name") or "").split(",")[0], "lat": m["lat"], "lon": m["lon"], "fuente": "METAR",
                    "alt_m": m.get("elev"),
                    "temp_c": m["temp"], "viento_kmh": round(m["wspd"] * 1.852) if isinstance(m.get("wspd"), (int, float)) else None,
                    "racha_kmh": round(m["wgst"] * 1.852) if isinstance(m.get("wgst"), (int, float)) else None,
                    "humedad_pct": _rh(m.get("temp"), m.get("dewp")), "presion_hpa": m.get("altim"),
                    "hora": m["reportTime"][:19] + "Z"})
    _cache[key] = (time.time(), out)
    return _filter(out, lat, lon, km, alt_ref)


def _filter(rows: list[dict], lat: float, lon: float, km: float, alt_ref: float | None = None) -> list[dict]:
    res = []
    for o in rows:
        dist = haversine(lat, lon, o["lat"], o["lon"])
        if dist <= km and representativa(o.get("alt_m"), alt_ref):
            res.append({**o, "dist_km": round(dist)})
    return sorted(res, key=lambda o: o["dist_km"])


async def _xema_stations(http: httpx.AsyncClient) -> list[dict]:
    global _xema_meta
    if time.time() - _xema_meta[0] < 86400 and _xema_meta[1]:
        return _xema_meta[1]
    r = await http.get(f"{XEMA}/yqwd-vj5e.json", params={"$limit": 2000, "$select": "codi_estacio,nom_estacio,latitud,longitud,altitud,nom_estat_ema"},
                       headers=UA, timeout=10)
    r.raise_for_status()
    st = []
    for s in r.json():
        if not (s.get("latitud") and s.get("longitud")):
            continue
        try:
            alt = float(s["altitud"]) if s.get("altitud") not in (None, "") else None
        except ValueError:
            alt = None
        st.append({"codi": s["codi_estacio"], "nom": s["nom_estacio"], "lat": float(s["latitud"]), "lon": float(s["longitud"]), "alt": alt,
                   "operativa": (s.get("nom_estat_ema") or "Operativa").startswith("Operativa")})
    _xema_meta = (time.time(), st)
    return st


async def _bajar_vivas(http: httpx.AsyncClient) -> bool:
    global _vivas
    desde = (datetime.now(timezone.utc) - timedelta(minutes=150)).strftime("%Y-%m-%dT%H:%M:%S")
    try:
        r = await http.get(f"{XEMA}/nzvn-apee.json", params={"$where": f"codi_variable in ({_VARS}) AND data_lectura > '{desde}'",
                                                             "$limit": 30000, "$select": "codi_estacio,codi_variable,data_lectura,valor_lectura"},
                           headers=UA, timeout=20)
        r.raise_for_status()
        lect: dict[tuple[str, str], list[tuple[str, float]]] = {}
        for x in r.json():
            try:
                lect.setdefault((x["codi_estacio"], x["codi_variable"]), []).append((x["data_lectura"], float(x["valor_lectura"])))
            except (KeyError, TypeError, ValueError):
                continue
    except Exception as e:  # noqa: BLE001
        log.warning("XEMA (todas): %s %s", type(e).__name__, e)
        return False
    if lect:
        _vivas = (time.time(), lect)
    return bool(lect)


async def lecturas_vivas(http: httpx.AsyncClient) -> dict[tuple[str, str], list[tuple[str, float]]] | None:
    """Últimas lecturas XEMA de todas las estaciones. Con copia de menos de VIVAS_MAX no espera nunca (renueva en segundo plano)."""
    global _vivas_tarea
    edad = time.time() - _vivas[0]
    if edad < VIVAS_TTL:
        return _vivas[1]
    if edad < VIVAS_MAX and _vivas[1]:
        if _vivas_tarea is None or _vivas_tarea.done():
            _vivas_tarea = asyncio.create_task(_bajar_vivas(http))
        return _vivas[1]
    return _vivas[1] if await _bajar_vivas(http) else None


async def bucle_vivas(http: httpx.AsyncClient) -> None:
    """Cada 9 min, las últimas lecturas XEMA (en cada proceso: la copia es de memoria). Nunca termina por un fallo."""
    while True:
        await _bajar_vivas(http)
        await asyncio.sleep(VIVAS_TTL - 60)


async def xema_near(http: httpx.AsyncClient, lat: float, lon: float, km: float = 40, n: int = 4, alt_ref: float | None = None,
                    hacia: datetime | None = None) -> list[dict]:
    """Estaciones XEMA (Meteocat) cercanas y operativas. `alt_ref`: solo las de altitud parecida (verificación). `hacia` (UTC): la lectura más
    próxima a esa hora del archivo en lugar de la última."""
    if not (40.4 <= lat <= 43.0 and 0.0 <= lon <= 3.5):   # fuera de Cataluña ni se consulta
        return []
    key = ("xema", round(lat, 2), round(lon, 2), round(km), n, None if alt_ref is None else round(alt_ref), hacia.isoformat() if hacia else None)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    objetivo = hacia or datetime.now(timezone.utc)
    try:
        near = sorted(((haversine(lat, lon, s["lat"], s["lon"]), s) for s in await _xema_stations(http) if s.get("operativa", True)), key=lambda x: x[0])
        near = [(d, s) for d, s in near if d <= km and representativa(s.get("alt"), alt_ref)][:12]
        if not near:
            return []
        vivas = await lecturas_vivas(http) if hacia is None else None
        codes = ",".join(f"'{s['codi']}'" for _, s in near)
        desde = (objetivo - timedelta(hours=3 if hacia is None else 1)).strftime("%Y-%m-%dT%H:%M:%S")
        hasta = (objetivo + timedelta(minutes=10 if hacia is None else 60)).strftime("%Y-%m-%dT%H:%M:%S")
        lect: dict[tuple[str, str], list[tuple[str, float]]] = {}
        if vivas is not None:
            mias = {s["codi"] for _, s in near}
            lect = {k: v for k, v in vivas.items() if k[0] in mias}
        else:
            r = await http.get(f"{XEMA}/nzvn-apee.json", params={
                "$where": f"codi_estacio in ({codes}) AND codi_variable in ({_VARS}) "
                          f"AND data_lectura > '{desde}' AND data_lectura <= '{hasta}'",
                "$order": "data_lectura DESC", "$limit": 1500, "$select": "codi_estacio,codi_variable,data_lectura,valor_lectura"},
                headers=UA, timeout=12)
            r.raise_for_status()
            for x in r.json():
                try:
                    lect.setdefault((x["codi_estacio"], x["codi_variable"]), []).append((x["data_lectura"], float(x["valor_lectura"])))
                except (KeyError, TypeError, ValueError):
                    continue
    except Exception as e:  # noqa: BLE001
        log.warning("XEMA: %s %s", type(e).__name__, e)
        return []
    out = []
    for dist, s in near:
        t = _mas_cercana(lect.get((s["codi"], "32"), []), objetivo)
        if t is None:
            continue
        hora_t = datetime.fromisoformat(t[0][:19])
        g = lambda v: _mas_cercana(lect.get((s["codi"], v), []), objetivo) or (None, None)  # noqa: E731
        vv, rf, hr, pr, dv = g("30"), g("50"), g("33"), g("34"), g("31")
        ll = [(datetime.fromisoformat(d[:19]), v) for d, v in lect.get((s["codi"], "35"), [])]
        hora_ll = [v for d, v in ll if hora_t - timedelta(minutes=59) <= d <= hora_t]   # litros/m² de la hora que acaba en la lectura de temperatura
        mm = round(sum(hora_ll), 1) if hora_ll else None
        out.append({"id": s["codi"], "nombre": s["nom"], "lat": s["lat"], "lon": s["lon"], "dist_km": round(dist), "fuente": "XEMA", "alt_m": s.get("alt"),
                    "temp_c": t[1], "viento_kmh": round(vv[1] * 3.6) if vv[1] is not None else None,
                    "racha_kmh": round(rf[1] * 3.6) if rf[1] is not None else None, "humedad_pct": round(hr[1]) if hr[1] is not None else None,
                    "presion_hpa": pr[1], "dir_viento_deg": round(dv[1]) if dv[1] is not None else None, "lluvia_1h_mm": mm, "hora": t[0][:19] + "Z"})
        if len(out) >= n:
            break
    _cache[key] = (time.time(), out)
    if len(_cache) > 300:
        _cache.pop(next(iter(_cache)))
    return out


async def nearby(http: httpx.AsyncClient, lat: float, lon: float, km: float = 40, alt_ref: float | None = None,
                 hacia: datetime | None = None) -> list[dict]:
    """METAR + XEMA cercanos, de más a menos cerca (con `alt_m`). `alt_ref` y `hacia`: ver metar_near y xema_near (los usa la verificación)."""
    res = await asyncio.gather(metar_near(http, lat, lon, km, alt_ref, hacia), xema_near(http, lat, lon, km, alt_ref=alt_ref, hacia=hacia),
                               return_exceptions=True)
    rows = [o for r in res if isinstance(r, list) for o in r]
    return sorted(rows, key=lambda o: o["dist_km"])
