"""«Ahora y próximas horas» (dic-2026): tiempo actual y lluvia de 15 en 15 minutos en las próximas 3 h, con una frase clara por reglas.

La lluvia cada 15 min viene de Open-Meteo `minutely_15` (en Europa, de los modelos de alta resolución que la calculan de verdad cada
15 min: DWD ICON-D2 y Météo-France AROME; fuera, interpolada de la horaria). Se contrasta con lo que miden las estaciones oficiales más
cercanas (≤ 15 km) en la última hora. Una consulta ligera (≈ 1 de cuota) con caché de 10 min por punto. Nunca lanza hacia fuera."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import openmeteo, sources

log = logging.getLogger("meteoguilda.ahora")
TTL = 600
PASOS = 12                        # 12 × 15 min = 3 h
LLUVIA_MM = 0.1                   # mm en 15 min a partir de los que se considera que llueve
CORRIENTE = "temperature_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,wind_gusts_10m,cloud_cover,is_day,relative_humidity_2m"
_cache: dict[tuple, tuple[float, dict]] = {}


def intensidad(mm_15: float) -> str:
    mmh = mm_15 * 4
    return "débil" if mmh < 2 else "moderada" if mmh < 10 else "fuerte" if mmh < 30 else "muy fuerte"


def frase(pasos: list[dict], llueve_ahora: bool) -> str:
    """Frase por reglas a partir de los tramos de 15 min [{hora 'HH:MM', mm}]."""
    con = [p for p in pasos if (p["mm"] or 0) >= LLUVIA_MM]
    total = round(sum(p["mm"] or 0 for p in pasos), 1)
    if llueve_ahora:
        seco = next((p for p in pasos if (p["mm"] or 0) < LLUVIA_MM), None)
        if not con:
            return "Llueve ahora según las estaciones cercanas, pero los modelos no la ven seguir: debería parar pronto."
        if seco and seco is not pasos[0]:
            return f"Llueve ({intensidad(max(p['mm'] for p in con))}) y debería parar hacia las {seco['hora']}."
        if not seco:
            return f"Lluvia {intensidad(max(p['mm'] for p in con))} durante las próximas 3 h (≈ {total} mm)."
    if not con:
        return "Sin lluvia en las próximas 3 horas."
    ini = con[0]
    fin = next((p for p in pasos[pasos.index(ini):] if (p["mm"] or 0) < LLUVIA_MM), None)
    texto = f"Lluvia {intensidad(max(p['mm'] for p in con))} a partir de las {ini['hora']}" if ini is not pasos[0] else \
        f"Lluvia {intensidad(max(p['mm'] for p in con))} ya"
    return texto + (f", hasta las {fin['hora']}" if fin else "") + f" (≈ {total} mm en 3 h)."


async def obtener(http: httpx.AsyncClient, lat: float, lon: float, ahora: datetime | None = None) -> dict | None:
    k = (round(lat, 2), round(lon, 2))
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    try:
        r = await http.get(openmeteo.URL, params={"latitude": lat, "longitude": lon, "current": CORRIENTE, "minutely_15": "precipitation",
                                                  "forecast_minutely_15": PASOS + 4, "timezone": "auto", "wind_speed_unit": "kmh"}, timeout=15)
        r.raise_for_status()
        d = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("ahora %s: %s %s", k, type(e).__name__, e)
        return hit[1] if hit else None
    out = resumir(d, await _estaciones(http, lat, lon), ahora)
    if len(_cache) > 300:
        _cache.pop(next(iter(_cache)))
    _cache[k] = (time.time(), out)
    return out


async def _estaciones(http, lat: float, lon: float) -> list[dict]:
    try:
        est = await sources.nearby(http, lat, lon, 15)
    except Exception:  # noqa: BLE001
        return []
    limite = datetime.now(timezone.utc) - timedelta(minutes=75)
    return [o for o in est if o.get("lluvia_1h_mm") is not None and o.get("hora")
            and datetime.fromisoformat(o["hora"].replace("Z", "+00:00")) >= limite]


def resumir(d: dict, estaciones: list[dict], ahora: datetime | None = None) -> dict:
    off = timedelta(seconds=d.get("utc_offset_seconds", 0))
    ahora_local = ((ahora or datetime.now(timezone.utc)) + off).replace(tzinfo=None)
    m = d.get("minutely_15") or {}
    pasos = []
    for t, mm in zip(m.get("time", []), m.get("precipitation", [])):
        hora = datetime.fromisoformat(t)
        if hora + timedelta(minutes=15) <= ahora_local:
            continue
        pasos.append({"time": t, "hora": t[11:16], "mm": None if mm is None else round(mm, 2)})
        if len(pasos) >= PASOS:
            break
    midiendo = [o for o in estaciones if (o.get("lluvia_1h_mm") or 0) >= 0.2]
    llueve = bool(midiendo) and (midiendo[0].get("dist_km") or 99) <= 10
    c = d.get("current") or {}
    return {"actual": {"temp_c": c.get("temperature_2m"), "sensacion_c": c.get("apparent_temperature"), "humedad_pct": c.get("relative_humidity_2m"),
                       "viento_kmh": c.get("wind_speed_10m"), "racha_kmh": c.get("wind_gusts_10m"), "nubes_pct": c.get("cloud_cover"),
                       "codigo": c.get("weather_code"), "es_de_dia": bool(c.get("is_day")), "hora": c.get("time")},
            "proximas_3h": pasos, "frase": frase(pasos, llueve) if pasos else None,
            "estaciones": [{"nombre": o.get("nombre") or o.get("id"), "fuente": o.get("fuente"), "dist_km": o.get("dist_km"),
                            "lluvia_1h_mm": o.get("lluvia_1h_mm"), "hora": o.get("hora")} for o in estaciones[:3]],
            "llueve_segun_estaciones": llueve,
            "metodo": "Lluvia cada 15 min de los modelos de alta resolución (ICON-D2, AROME) vía Open-Meteo, contrastada con lo medido en la "
                      "última hora por las estaciones oficiales a ≤ 15 km."}
