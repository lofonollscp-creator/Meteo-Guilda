"""Observaciones de las estaciones automáticas de AEMET (OpenData, con `AEMET_API_KEY`) para la verificación de los modelos (dic-2026).

- Inventario de estaciones (posición y altitud) una vez por semana.
- Observación horaria de una estación: las últimas ~12 h (`/observacion/convencional/datos/estacion/{idema}`); caché de 30 min por estación.
AEMET responde en dos pasos (una URL de «datos» y luego los datos) y limita las consultas: solo se piden las pocas estaciones cercanas a un
lugar verificado, y nunca más de MAX_ESTACIONES por consulta. Mismo formato que METAR y XEMA (sources.py). Nunca lanza."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone

import httpx

from . import aemet_limite, sources

log = logging.getLogger("meteoguilda.aemet_obs")
BASE = "https://opendata.aemet.es/opendata/api"
MAX_ESTACIONES = 3
TTL_OBS = 1800
TTL_INV = 7 * 86400
_inv: tuple[float, list[dict]] = (0.0, [])
_obs: dict[str, tuple[float, list[dict]]] = {}
_sem = asyncio.Semaphore(2)


def _clave() -> str | None:
    return os.environ.get("AEMET_API_KEY") or None


def dms(s: str) -> float:
    """'413156N' → 41.532…; 'W'/'S' en negativo."""
    v = int(s[:-1])
    x = v // 10000 + (v // 100) % 100 / 60 + v % 100 / 3600
    return -x if s[-1] in "SW" else x


async def _dos_pasos(http: httpx.AsyncClient, ruta: str) -> list | None:
    async with _sem:
        r = await aemet_limite.get(http, f"{BASE}{ruta}", headers={"api_key": _clave() or "", "Accept": "application/json"}, timeout=12)
        meta = r.json()
        if meta.get("estado") != 200 or not meta.get("datos"):
            return None
        d = await http.get(meta["datos"], timeout=20)
        d.raise_for_status()
        if not d.content:
            return None
        try:
            return d.json()
        except UnicodeDecodeError:                           # AEMET sirve parte de sus ficheros en latin-1
            return json.loads(d.content.decode("latin-1"))


async def inventario(http: httpx.AsyncClient) -> list[dict]:
    global _inv
    if _inv[1] and time.time() - _inv[0] < TTL_INV:
        return _inv[1]
    try:
        filas = await _dos_pasos(http, "/valores/climatologicos/inventarioestaciones/todasestaciones") or []
        est = []
        for s in filas:
            try:
                est.append({"id": s["indicativo"], "nombre": s.get("nombre", "").title(), "lat": dms(s["latitud"]), "lon": dms(s["longitud"]),
                            "alt": float(s["altitud"])})
            except (KeyError, ValueError, TypeError):
                continue
        if est:
            _inv = (time.time(), est)
    except aemet_limite.Frenado:
        pass
    except Exception as e:  # noqa: BLE001
        log.warning("AEMET inventario: %s %s", type(e).__name__, e)
    return _inv[1]


async def _observaciones(http: httpx.AsyncClient, idema: str) -> list[dict]:
    hit = _obs.get(idema)
    if hit and time.time() - hit[0] < TTL_OBS:
        return hit[1]
    try:
        filas = await _dos_pasos(http, f"/observacion/convencional/datos/estacion/{idema}") or []
    except aemet_limite.Frenado:
        return hit[1] if hit else []
    except Exception as e:  # noqa: BLE001
        log.warning("AEMET %s: %s %s", idema, type(e).__name__, e)
        return hit[1] if hit else []
    if len(_obs) > 200:
        _obs.clear()
    _obs[idema] = (time.time(), filas)
    return filas


async def cerca(http: httpx.AsyncClient, lat: float, lon: float, km: float = 25, alt_ref: float | None = None,
                hacia: datetime | None = None) -> list[dict]:
    """Estaciones de AEMET a ≤ km (y de altitud parecida a `alt_ref`) con la lectura horaria más próxima a `hacia` (o la última), en el formato
    de sources.py. Sin clave, fuera de España o si `hacia` es anterior a lo que guarda AEMET (~12 h), lista vacía."""
    if not _clave() or not (27.0 <= lat <= 44.5 and -19.0 <= lon <= 5.0):
        return []
    objetivo = hacia or datetime.now(timezone.utc)
    if (datetime.now(timezone.utc) - objetivo).total_seconds() > 11 * 3600:
        return []
    est = sorted(((sources.haversine(lat, lon, s["lat"], s["lon"]), s) for s in await inventario(http)), key=lambda x: x[0])
    est = [(d, s) for d, s in est if d <= km and sources.representativa(s["alt"], alt_ref)][:MAX_ESTACIONES]
    out = []
    for d, s in est:
        lecturas = [x for x in await _observaciones(http, s["id"]) if x.get("fint") and x.get("ta") is not None]
        if not lecturas:
            continue
        x = min(lecturas, key=lambda x: abs((datetime.fromisoformat(x["fint"].replace("+0000", "+00:00")) - objetivo).total_seconds()))
        hora = datetime.fromisoformat(x["fint"].replace("+0000", "+00:00"))
        if abs((hora - objetivo).total_seconds()) > 35 * 60:
            continue
        out.append({"id": s["id"], "nombre": s["nombre"], "lat": s["lat"], "lon": s["lon"], "dist_km": round(d), "fuente": "AEMET",
                    "alt_m": x.get("alt", s["alt"]), "temp_c": x["ta"],
                    "viento_kmh": round(x["vv"] * 3.6) if isinstance(x.get("vv"), (int, float)) else None,
                    "racha_kmh": round(x["vmax"] * 3.6) if isinstance(x.get("vmax"), (int, float)) else None,
                    "humedad_pct": round(x["hr"]) if isinstance(x.get("hr"), (int, float)) else None, "presion_hpa": x.get("pres"),
                    "dir_viento_deg": x.get("dv"), "lluvia_1h_mm": x.get("prec"), "hora": hora.strftime("%Y-%m-%dT%H:%M:%SZ")})
    return out
