"""Previsión oficial de AEMET por municipio (OpenData, con `AEMET_API_KEY`) como referencia junto a la de los modelos (dic-2026).

- Municipio: el más cercano al punto (≤ MAX_KM) del maestro de municipios de AEMET (8 000, se descarga una vez al mes).
- Previsión diaria del municipio (7 días): mínima y máxima, probabilidad de precipitación por día y por tramos de 6 h, estado del cielo,
  viento, racha máxima y cota de nieve. Caché de 3 h por municipio.
- AEMET limita las consultas por minuto y la misma clave sirve observaciones, avisos y aludes: si responde 429, se espera ESPERA_429_S
  antes de volver a pedir nada. Nunca lanza: sin clave, fuera de España o con AEMET caída, None.
- No entra en la media de los modelos: se enseña al lado («AEMET dice…») y la IA la ve para decir si coinciden."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

import httpx

from . import sources

log = logging.getLogger("meteoguilda.aemet_prevision")
BASE = "https://opendata.aemet.es/opendata/api"
MAX_KM = 15
TTL_PREV = 3 * 3600
TTL_MUNI = 30 * 86400
ESPERA_429_S = 300
_muni: tuple[float, list[dict]] = (0.0, [])
_prev: dict[str, tuple[float, dict | None]] = {}
_estado = {"frenado_hasta": 0.0}
_sem = asyncio.Semaphore(1)
_lock_muni = asyncio.Lock()


def _clave() -> str | None:
    return os.environ.get("AEMET_API_KEY") or None


def _json(content: bytes):
    """AEMET mezcla UTF-8 y Latin-1 (y la cabecera no siempre dice la verdad)."""
    try:
        return json.loads(content.decode("utf-8"))
    except UnicodeDecodeError:
        return json.loads(content.decode("latin-1"))


async def _dos_pasos(http: httpx.AsyncClient, ruta: str):
    if time.time() < _estado["frenado_hasta"]:
        return None
    async with _sem:
        r = await http.get(f"{BASE}{ruta}", headers={"api_key": _clave() or "", "Accept": "application/json"}, timeout=15)
        if r.status_code == 429:
            _estado["frenado_hasta"] = time.time() + ESPERA_429_S
            log.info("AEMET 429: pausa de %s s", ESPERA_429_S)
            return None
        r.raise_for_status()
        meta = _json(r.content)
        if not isinstance(meta, dict) or meta.get("estado") != 200 or not meta.get("datos"):
            return None
        d = await http.get(meta["datos"], timeout=40)
        d.raise_for_status()
        return _json(d.content) if d.content else None


def leer_municipios(lista: list) -> list[dict]:
    out = []
    for m in lista or []:
        try:
            out.append({"id": str(m["id"]).removeprefix("id"), "nombre": m["nombre"], "lat": float(m["latitud_dec"]), "lon": float(m["longitud_dec"]),
                        "url": m.get("url")})
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def municipios(http: httpx.AsyncClient) -> list[dict]:
    global _muni
    if _muni[1] and time.time() - _muni[0] < TTL_MUNI:
        return _muni[1]
    async with _lock_muni:
        if _muni[1] and time.time() - _muni[0] < TTL_MUNI:
            return _muni[1]
        try:
            lista = leer_municipios(await _dos_pasos(http, "/maestro/municipios") or [])
            if lista:
                _muni = (time.time(), lista)
        except Exception as e:  # noqa: BLE001
            log.warning("AEMET municipios: %s %s", type(e).__name__, e)
    return _muni[1]


def cercano(lista: list[dict], lat: float, lon: float, max_km: float = MAX_KM) -> dict | None:
    if not lista:
        return None
    d, m = min(((sources.haversine(lat, lon, x["lat"], x["lon"]), x) for x in lista), key=lambda t: t[0])
    return {**m, "dist_km": round(d, 1)} if d <= max_km else None


def _valor(x) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _periodo(lista: list | None, periodo: str, campo: str = "value"):
    for x in lista or []:
        if x.get("periodo") == periodo:
            return x.get(campo)
    return None


def leer_prevision(j: list, muni: dict) -> dict | None:
    """Respuesta de /prediccion/especifica/municipio/diaria → {municipio, dias: […]}."""
    try:
        dias_raw = j[0]["prediccion"]["dia"]
    except (IndexError, KeyError, TypeError):
        return None
    dias = []
    for d in dias_raw:
        t = d.get("temperatura") or {}
        pp = d.get("probPrecipitacion") or []
        tramos = {p: _valor(_periodo(pp, p)) for p in ("00-06", "06-12", "12-18", "18-24")}
        prob = _valor(_periodo(pp, "00-24"))
        if prob is None:                                 # días lejanos: solo vienen 00-12 / 12-24 o sin periodo
            vals = [_valor(x.get("value")) for x in pp if _valor(x.get("value")) is not None]
            prob = max(vals) if vals else None
        cielo = _periodo(d.get("estadoCielo"), "00-24", "descripcion") or next((x.get("descripcion") for x in d.get("estadoCielo") or [] if x.get("descripcion")), None)
        viento = next((x for x in d.get("viento") or [] if x.get("periodo") in ("00-24", None)), None) or ((d.get("viento") or [None])[0])
        racha = [_valor(x.get("value")) for x in d.get("rachaMax") or []]
        cota = [_valor(x.get("value")) for x in d.get("cotaNieveProv") or []]
        dias.append({"fecha": str(d.get("fecha", ""))[:10], "temp_min_c": _valor(t.get("minima")), "temp_max_c": _valor(t.get("maxima")),
                     "prob_lluvia_pct": prob, "prob_lluvia_6h_pct": {k: v for k, v in tramos.items() if v is not None} or None,
                     "cielo": cielo or None, "viento_kmh": _valor((viento or {}).get("velocidad")), "viento_dir": (viento or {}).get("direccion") or None,
                     "racha_max_kmh": max([x for x in racha if x is not None], default=None),
                     "cota_nieve_m": min([x for x in cota if x is not None], default=None)})
    nombre = j[0].get("nombre") or muni["nombre"]
    return {"municipio": nombre, "id": muni["id"], "dist_km": muni.get("dist_km"), "dias": dias, "fuente": "AEMET",
            "enlace": f"https://www.aemet.es/es/eltiempo/prediccion/municipios/{muni['url']}" if muni.get("url") else "https://www.aemet.es"}


async def prevision(http: httpx.AsyncClient, lat: float, lon: float) -> dict | None:
    """Previsión oficial del municipio más cercano (caché 3 h). None sin clave, fuera de España, sin municipio cerca o con AEMET caída."""
    if not _clave() or not (35.0 <= lat <= 44.5 and -18.5 <= lon <= 5.0):
        return None
    muni = cercano(await municipios(http), lat, lon)
    if not muni:
        return None
    hit = _prev.get(muni["id"])
    if hit and time.time() - hit[0] < TTL_PREV:
        return {**hit[1], "dist_km": muni["dist_km"]} if hit[1] else None
    try:
        j = await _dos_pasos(http, f"/prediccion/especifica/municipio/diaria/{muni['id']}")
        out = leer_prevision(j, muni) if j else None
    except Exception as e:  # noqa: BLE001
        log.warning("AEMET previsión %s: %s %s", muni["id"], type(e).__name__, e)
        return hit[1] if hit else None
    if out is None and hit:
        return hit[1]
    if len(_prev) > 500:
        _prev.pop(next(iter(_prev)))
    _prev[muni["id"]] = (time.time(), out)
    return out


def en_cache(lat: float, lon: float) -> dict | None:
    """La previsión oficial ya descargada para el punto (sin pedir nada a AEMET), para el contexto de la IA."""
    muni = cercano(_muni[1], lat, lon)
    hit = _prev.get(muni["id"]) if muni else None
    return hit[1] if hit and time.time() - hit[0] < TTL_PREV else None


def comparar(oficial: dict, dias_guilda: list[dict]) -> list[dict]:
    """Día a día: máxima, mínima y lluvia de Guilda frente a AEMET, y si coinciden (± 2 °C; lluvia: los dos dicen que sí o que no)."""
    g = {d["fecha"]: d for d in dias_guilda or []}
    out = []
    for a in oficial.get("dias") or []:
        d = g.get(a["fecha"])
        if not d:
            continue
        fila: dict = {"fecha": a["fecha"], "guilda_temp_max_c": d.get("temp_max_c"), "aemet_temp_max_c": a["temp_max_c"], "guilda_temp_min_c": d.get("temp_min_c"),
                      "aemet_temp_min_c": a["temp_min_c"], "guilda_lluvia_mm": d.get("lluvia_mm"), "aemet_prob_lluvia_pct": a["prob_lluvia_pct"]}
        dif = [abs(x - y) for x, y in ((d.get("temp_max_c"), a["temp_max_c"]), (d.get("temp_min_c"), a["temp_min_c"])) if x is not None and y is not None]
        lluvia_g = (d.get("lluvia_mm") or 0) >= 1
        lluvia_a = None if a["prob_lluvia_pct"] is None else a["prob_lluvia_pct"] >= 50
        fila["coinciden"] = (max(dif) <= 2 if dif else True) and (lluvia_a is None or lluvia_g == lluvia_a)
        out.append(fila)
    return out
