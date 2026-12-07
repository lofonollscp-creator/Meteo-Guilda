"""Pasos de satélites de aficionados (y la ISS) con SGP4.

TLE de AMSAT (aficionados, con los nombres de uso: SO-50, AO-27…) y ARISS (ISS), y de CelesTrak como complemento. CelesTrak bloquea
a veces la IP del servidor: por eso NINGUNA petición espera a la red si hay copia guardada (memoria o base). La copia se sirve al
momento y se renueva en segundo plano; tras un fallo, esa fuente no se vuelve a intentar hasta REINTENTO_S.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone

import httpx
from sgp4.api import Satrec, jday

from .db import pool

log = logging.getLogger("meteoguilda.satellites")
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php"
# en este orden: si un satélite sale en dos, manda el nombre de la primera fuente (ARISS da «ISS (ZARYA)», AMSAT solo «ISS»)
SOURCES: dict[str, tuple[str, dict | None]] = {
    "iss": ("https://live.ariss.org/iss.txt", None),
    "amsat": ("https://www.amsat.org/tle/current/nasabare.txt", None),
    "amateur": (CELESTRAK, {"GROUP": "amateur", "FORMAT": "tle"}),
    "stations": (CELESTRAK, {"GROUP": "stations", "FORMAT": "tle"}),
}
TTL = 12 * 3600
REINTENTO_S = 30 * 60
TIMEOUT_S = 10
# Datos conocidos y estables de la ISS (Región 1 IARU); verifica siempre en ariss.org: pueden cambiar.
ISS_INFO = {"aprs": "145,825 MHz (digipetidor APRS)", "voz": "bajada 145,800 MHz FM; subida 145,200 MHz (Región 1)"}
WGS_A, WGS_F = 6378.137, 1 / 298.257223563
_mem: dict[str, tuple[float, str]] = {}
_reintento: dict[str, float] = {}
_tareas: dict[str, asyncio.Task] = {}


def parse_tles(text: str) -> list[dict]:
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    out = []
    for i in range(0, len(lines) - 2, 3):
        name, l1, l2 = lines[i].strip(), lines[i + 1], lines[i + 2]
        if l1.startswith("1 ") and l2.startswith("2 "):
            out.append({"name": name, "norad": int(l1[2:7]), "l1": l1, "l2": l2})
    return out


async def _bajar(client: httpx.AsyncClient, key: str) -> bool:
    """Descarga una fuente; si falla, no se reintenta hasta REINTENTO_S (la copia vieja sigue sirviendo)."""
    url, params = SOURCES[key]
    try:
        r = await client.get(url, params=params, timeout=TIMEOUT_S, follow_redirects=True)
        r.raise_for_status()
        if not parse_tles(r.text):
            raise ValueError("respuesta sin TLE")
        _mem[key] = (time.time(), r.text)
        await asyncio.to_thread(_db_put, f"tle:{key}", r.text)
        return True
    except (httpx.HTTPError, OSError, ValueError) as e:
        _reintento[key] = time.time() + REINTENTO_S
        log.warning("TLE %s: %s (se reintenta en %d min)", key, type(e).__name__, REINTENTO_S // 60)
        return False


def _en_fondo(client: httpx.AsyncClient, key: str) -> None:
    if key in _tareas:
        return
    t = asyncio.create_task(_bajar(client, key))
    _tareas[key] = t
    t.add_done_callback(lambda _: _tareas.pop(key, None))


async def load_tles(client: httpx.AsyncClient) -> list[dict]:
    """TLE de todas las fuentes. Con copia guardada no espera nunca a la red (renueva en segundo plano); sin ninguna copia, espera."""
    ahora = time.time()
    sin_copia = []
    for key in SOURCES:
        hit = _mem.get(key)
        if hit is None:
            hit = await asyncio.to_thread(_db_get_ts, f"tle:{key}")
            if hit:
                _mem[key] = hit
        caducada = hit is None or ahora - hit[0] >= TTL
        if caducada and ahora >= _reintento.get(key, 0):
            if hit:
                _en_fondo(client, key)
            else:
                sin_copia.append(key)
    if sin_copia and not any(k in _mem for k in SOURCES):
        await asyncio.gather(*(_bajar(client, k) for k in sin_copia))
    elif sin_copia:
        for k in sin_copia:
            _en_fondo(client, k)
    seen, out = set(), []
    for key in SOURCES:
        for s in parse_tles(_mem.get(key, (0, ""))[1]):
            if s["norad"] not in seen:
                seen.add(s["norad"]); out.append(s)
    return out


def edad_h() -> float | None:
    """Horas desde la última descarga correcta de TLE (la más reciente de las fuentes), para el estado del servicio."""
    ts = [v[0] for v in _mem.values() if v[0] > 0]
    return round((time.time() - max(ts)) / 3600, 1) if ts else None


def _db_get_ts(k: str) -> tuple[float, str] | None:
    try:
        with pool().connection() as con:
            r = con.execute("SELECT v, updated_at FROM kv_cache WHERE k = %s", [k]).fetchone()
        return (r["updated_at"].timestamp(), r["v"]) if r and r["v"] else None
    except Exception:  # noqa: BLE001
        return None


def _db_put(k: str, v: str) -> None:
    try:
        with pool().connection() as con:
            con.execute("INSERT INTO kv_cache (k, v) VALUES (%s, %s) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, updated_at = now()", [k, v])
    except Exception:  # noqa: BLE001
        pass


def _db_get(k: str) -> str | None:
    try:
        with pool().connection() as con:
            r = con.execute("SELECT v FROM kv_cache WHERE k = %s", [k]).fetchone()
        return r["v"] if r else None
    except Exception:  # noqa: BLE001
        return None


def _gmst(jd_ut1: float) -> float:
    d = jd_ut1 - 2451545.0
    return math.radians((280.46061837 + 360.98564736629 * d) % 360)


def observer_ecef(lat: float, lon: float, alt_m: float = 0) -> tuple[float, float, float]:
    la, lo = math.radians(lat), math.radians(lon)
    e2 = WGS_F * (2 - WGS_F)
    n = WGS_A / math.sqrt(1 - e2 * math.sin(la) ** 2)
    h = alt_m / 1000
    return ((n + h) * math.cos(la) * math.cos(lo), (n + h) * math.cos(la) * math.sin(lo), (n * (1 - e2) + h) * math.sin(la))


def look_angles(sat: Satrec, when: datetime, lat: float, lon: float, alt_m: float = 0) -> tuple[float, float, float] | None:
    """(azimut°, elevación°, distancia km) del satélite visto desde el observador."""
    jd, fr = jday(when.year, when.month, when.day, when.hour, when.minute, when.second + when.microsecond / 1e6)
    err, r, _ = sat.sgp4(jd, fr)
    if err:
        return None
    g = _gmst(jd + fr)
    x, y = r[0] * math.cos(g) + r[1] * math.sin(g), -r[0] * math.sin(g) + r[1] * math.cos(g)   # TEME -> ECEF
    ox, oy, oz = observer_ecef(lat, lon, alt_m)
    dx, dy, dz = x - ox, y - oy, r[2] - oz
    la, lo = math.radians(lat), math.radians(lon)
    e = -math.sin(lo) * dx + math.cos(lo) * dy
    n = -math.sin(la) * math.cos(lo) * dx - math.sin(la) * math.sin(lo) * dy + math.cos(la) * dz
    u = math.cos(la) * math.cos(lo) * dx + math.cos(la) * math.sin(lo) * dy + math.sin(la) * dz
    rng = math.sqrt(e * e + n * n + u * u)
    return (math.degrees(math.atan2(e, n)) % 360, math.degrees(math.asin(u / rng)), rng)


def passes(tle: dict, lat: float, lon: float, start: datetime, hours: float = 24, min_el: float = 10, alt_m: float = 0,
           step_s: int = 20) -> list[dict]:
    sat = Satrec.twoline2rv(tle["l1"], tle["l2"])
    out, cur, t = [], None, start
    end = start + timedelta(hours=hours)
    while t <= end:
        la = look_angles(sat, t, lat, lon, alt_m)
        if la and la[1] > 0:
            if cur is None:
                cur = {"aos": t, "track": []}
            cur["track"].append((t, la[0], la[1], la[2]))
        elif cur is not None:
            out.append(_finish(cur, tle, min_el))
            cur = None
        t += timedelta(seconds=step_s)
    if cur is not None:
        out.append(_finish(cur, tle, min_el))
    return [p for p in out if p and p["max_el"] >= min_el]


def _finish(cur: dict, tle: dict, min_el: float) -> dict | None:
    tr = cur["track"]
    best = max(tr, key=lambda p: p[2])
    return {"satelite": tle["name"], "norad": tle["norad"], "aos": tr[0][0].isoformat(), "aos_az": round(tr[0][1]),
            "max_el": round(best[2]), "max_el_t": best[0].isoformat(), "max_el_az": round(best[1]),
            "los": tr[-1][0].isoformat(), "los_az": round(tr[-1][1]), "duracion_s": int((tr[-1][0] - tr[0][0]).total_seconds()),
            "distancia_min_km": round(min(p[3] for p in tr)),
            "traza": [[round(p[1]), round(p[2], 1)] for p in tr[:: max(1, len(tr) // 40)]]}


def catalog(tles: list[dict]) -> list[dict]:
    return [{"norad": t["norad"], "nombre": t["name"], **({"info": ISS_INFO} if t["norad"] == 25544 else {})} for t in tles]
