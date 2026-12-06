"""Mapa de coberturas de repetidores (DMR, FM, D-STAR…) y estado en BrandMeister (dic-2026).

- Cobertura: la estimada por línea de vista de radio.compute_coverage (DEM, 24 rumbos, curvatura 4/3, altura de la antena), que ya se
  guardaba al pedirla repetidor a repetidor. Ahora se calcula en segundo plano para todos (primero DMR y lo que se está mirando en el
  mapa), sin prisas: unos pocos por hora para no cargar el servicio de elevaciones.
- BrandMeister: si el repetidor está conectado ahora (último contacto con la red), sus grupos de habla estáticos por slot con nombre
  y el máster. La API pública no da la actividad en directo (último escuchado), así que no se inventa.
Nunca lanza hacia fuera: sin base de datos o sin BrandMeister, listas vacías o None."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone

import httpx

from . import radio
from .db import pool

log = logging.getLogger("meteoguilda.radio_dmr")
BM = "https://api.brandmeister.network/v2"
POR_CICLO = 80            # coberturas por hora en segundo plano (relieve de mosaicos AWS, sin cuota: ≈ 12 min de trabajo)
PAUSA_S = 5
MAX_COLA = 200
EN_LINEA_MIN = 15         # BrandMeister: visto hace menos de esto → conectado
TTL_BM = 300
TTL_TG = 86400
_cola: deque[int] = deque()
_bm: dict[int, tuple[float, dict | None]] = {}
_tg: tuple[float, dict[str, str]] = (0.0, {})


def _modo(m: str | None) -> str | None:
    if not m or m.lower() in ("todos", "all"):
        return None
    return "D-STAR" if m.lower() in ("d-star", "dstar") else m.upper()


def _anillo(geo: dict | None) -> list[list[float]] | None:
    """GeoJSON Polygon → [[lat, lon], …] (lo que pinta MapKit/Leaflet sin más)."""
    try:
        return [[round(c[1], 4), round(c[0], 4)] for c in geo["coordinates"][0]]
    except (TypeError, KeyError, IndexError):
        return None


def mapa(bbox: tuple[float, float, float, float], modo: str | None = "DMR", banda: str | None = None, limite: int = 400) -> dict:
    """Repetidores de la zona con su polígono de cobertura estimada y cuántos faltan por calcular."""
    filas = radio.list_repeaters(bbox, banda, _modo(modo), None, limite, True)
    reps, faltan = [], []
    for r in filas:
        a = _anillo(r.get("coverage_geojson"))
        if not a:
            faltan.append(r["id"])
        reps.append({"id": r["id"], "indicativo": r["callsign"], "nombre": r["name"], "modo": r["mode"], "banda": r["band"],
                     "freq_mhz": r["freq_mhz"], "shift_khz": r["shift_khz"], "tono_hz": r["tone_hz"], "color_code": r["color_code"],
                     "dmr_id": r["dmr_id"], "red": r["network"], "lat": r["lat"], "lon": r["lon"], "altura_m": r["height_m"],
                     "cobertura": a})
    return {"repetidores": reps, "total": len(reps), "con_cobertura": len(reps) - len(faltan), "sin_calcular": faltan,
            "nota": "Cobertura estimada por línea de vista sobre el relieve (DEM ~90 m, curvatura 4/3, receptor a 1,5 m). No cuenta edificios "
                    "ni vegetación: dentro de la mancha lo normal es llegar con portátil; fuera, puede que sí desde un alto o con antena exterior."}


def encolar(ids: list[int]) -> int:
    """Pide calcular estas coberturas antes que el resto (lo que alguien está mirando en el mapa)."""
    n = 0
    for i in ids:
        if i not in _cola and len(_cola) < MAX_COLA:
            _cola.appendleft(i); n += 1
    return n


def _pendientes(n: int) -> list[int]:
    with pool().connection() as con:
        return [r["id"] for r in con.execute(
            "SELECT id FROM repeaters WHERE coverage IS NULL ORDER BY (mode = 'DMR') DESC, (mode = 'FM') DESC, id LIMIT %s", [n]).fetchall()]


async def rellenar(http: httpx.AsyncClient, n: int = POR_CICLO) -> int:
    """Calcula hasta n coberturas: primero la cola (mapa), luego DMR y FM sin calcular."""
    hechos = 0
    resto = await asyncio.to_thread(_pendientes, n)
    while hechos < n and (_cola or resto):
        rid = _cola.popleft() if _cola else resto.pop(0)
        try:
            r = await asyncio.to_thread(radio.get_repeater, rid, False)
            if r and not r["has_coverage"]:
                await radio.compute_coverage(http, rid)
                hechos += 1
                await asyncio.sleep(PAUSA_S)
        except Exception as e:  # noqa: BLE001
            log.info("cobertura %s: %s %s", rid, type(e).__name__, e)
            await asyncio.sleep(PAUSA_S)
    return hechos


def cubren(lat: float, lon: float, modo: str | None = "DMR", banda: str | None = None, km: float = 80) -> dict:
    """Qué repetidores llegan (según su cobertura estimada) a este punto, y los cercanos sin cobertura calculada."""
    filas = radio.repeaters_near(lat, lon, km, _modo(modo), banda, 200)
    si = [_ficha(r) for r in filas if r.get("covers_point")]
    sin = [r["id"] for r in filas if not r.get("has_coverage")]
    return {"cubren": si, "n": len(si), "cercanos_sin_calcular": len(sin), "_ids_sin": sin[:20]}


def _ficha(r: dict) -> dict:
    return {"id": r["id"], "indicativo": r["callsign"], "nombre": r["name"], "modo": r["mode"], "banda": r["band"], "freq_mhz": r["freq_mhz"],
            "shift_khz": r["shift_khz"], "tono_hz": r["tone_hz"], "color_code": r["color_code"], "dmr_id": r["dmr_id"],
            "dist_km": round(r["dist_km"], 1) if r.get("dist_km") is not None else None, "lat": r["lat"], "lon": r["lon"]}


# ---------- BrandMeister ----------
async def _nombres_tg(http: httpx.AsyncClient) -> dict[str, str]:
    global _tg
    if _tg[1] and time.time() - _tg[0] < TTL_TG:
        return _tg[1]
    try:
        r = await http.get(f"{BM}/talkgroup", timeout=20)
        r.raise_for_status()
        _tg = (time.time(), {str(k): str(v) for k, v in r.json().items()})
    except Exception as e:  # noqa: BLE001
        log.info("BrandMeister talkgroups: %s", e)
    return _tg[1]


def leer_bm(dev: dict, tgs: list, nombres: dict[str, str], ahora: datetime | None = None) -> dict:
    ahora = ahora or datetime.now(timezone.utc)
    try:
        visto = datetime.strptime(dev["last_seen"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        hace = (ahora - visto).total_seconds() / 60
    except (KeyError, TypeError, ValueError):
        visto, hace = None, None
    grupos = sorted(({"tg": int(t["talkgroup"]), "slot": int(t.get("slot") or 0), "nombre": nombres.get(str(t["talkgroup"]))}
                     for t in tgs or [] if str(t.get("talkgroup", "")).isdigit()), key=lambda g: (g["slot"], g["tg"]))
    return {"dmr_id": dev.get("id"), "indicativo": dev.get("callsign"), "en_linea": hace is not None and hace <= EN_LINEA_MIN,
            "visto": visto.isoformat() if visto else None, "hace_min": round(hace) if hace is not None else None,
            "master": dev.get("lastKnownMaster"), "color_code": dev.get("colorcode"), "tx_mhz": dev.get("tx"), "rx_mhz": dev.get("rx"),
            "equipo": dev.get("hardware"), "potencia_w": dev.get("pep"), "altura_m": dev.get("agl"), "grupos_estaticos": grupos,
            "enlace": f"https://brandmeister.network/?page=repeater&id={dev.get('id')}",
            "nota": "Estado y grupos estáticos de la API pública de BrandMeister. Los grupos dinámicos los activa cada usuario al hablar."}


async def estado_bm(http: httpx.AsyncClient, dmr_id: int) -> dict | None:
    """Estado del repetidor en BrandMeister (caché 5 min). None si no existe o la red no responde."""
    hit = _bm.get(dmr_id)
    if hit and time.time() - hit[0] < TTL_BM:
        return hit[1]
    try:
        r = await http.get(f"{BM}/device/{dmr_id}", timeout=15)
        if r.status_code == 404:
            out = None
        else:
            r.raise_for_status()
            t = await http.get(f"{BM}/device/{dmr_id}/talkgroup", timeout=15)
            out = leer_bm(r.json(), t.json() if t.status_code == 200 else [], await _nombres_tg(http))
    except Exception as e:  # noqa: BLE001
        log.info("BrandMeister %s: %s %s", dmr_id, type(e).__name__, e)
        return hit[1] if hit else None
    if len(_bm) > 2000:
        _bm.clear()
    _bm[dmr_id] = (time.time(), out)
    return out
