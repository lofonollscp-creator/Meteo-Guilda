"""«Ahora y próximas horas» (dic-2026): tiempo actual y lluvia de 15 en 15 minutos en las próximas 3 h, con una frase clara por reglas.

La lluvia cada 15 min viene de Open-Meteo `minutely_15` (en Europa, de los modelos de alta resolución que la calculan de verdad cada
15 min: DWD ICON-D2 y Météo-France AROME; fuera, interpolada de la horaria). Se contrasta con lo que miden las estaciones oficiales más
cercanas (≤ 15 km) en la última hora. Una consulta ligera (≈ 1 de cuota) con caché de 10 min por punto. Nunca lanza hacia fuera.

**Temperatura y humedad de ahora ajustadas a lo medido** (dic-2026): el modelo se equivoca a menudo 2-3 °C en el momento (isla de calor de
la ciudad, aire frío estancado en el valle). Con estaciones oficiales cercanas (XEMA, METAR) a altitud parecida, se mide la diferencia
estación − modelo A LA HORA DE CADA LECTURA (Meteocat publica con ~1 h de retraso; la lectura se lleva a la altitud del punto) y se suma al
modelo de ahora, ponderando por cercanía. Así no se enseña una lectura vieja ni el modelo sin corregir. Sin estaciones válidas, el modelo.
Lo servido se reutiliza 10 min; hasta 1 h se sirve al momento y se renueva en segundo plano."""
from __future__ import annotations

import asyncio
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
TTL_MAX = 3600                    # hasta aquí se sirve lo guardado al momento mientras se renueva
_cache: dict[tuple, tuple[float, dict]] = {}
_renovando: set[tuple] = set()
# ajuste a lo medido
MEDIDA_KM = 12                    # más lejos la estación ya no dice cómo está el punto
MEDIDA_ALT_M = 250                # diferencia de altitud máxima estación − punto
MEDIDA_EDAD_MIN = 100             # lecturas más viejas no se usan (Meteocat va ~1 h por detrás)
MEDIDA_MAX_C = 4.0                # diferencias mayores suelen ser de la estación (exposición), no del modelo
GRADIENTE_C_M = 0.0065            # °C por metro para llevar la lectura a la altitud del punto
OFICIALES = ("XEMA", "METAR", "AEMET")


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
    if hit and time.time() - hit[0] < TTL_MAX:          # al momento; se renueva por detrás
        if k not in _renovando:
            _renovando.add(k)
            t = asyncio.create_task(_calcular(http, lat, lon, k, None))
            t.add_done_callback(lambda _: _renovando.discard(k))
        return hit[1]
    return await _calcular(http, lat, lon, k, ahora)


async def _calcular(http: httpx.AsyncClient, lat: float, lon: float, k: tuple, ahora: datetime | None) -> dict | None:
    hit = _cache.get(k)

    async def modelo():
        r = await http.get(openmeteo.URL, params={"latitude": lat, "longitude": lon, "current": CORRIENTE,
                                                  "minutely_15": "precipitation,temperature_2m,relative_humidity_2m",
                                                  "past_minutely_15": 10, "forecast_minutely_15": PASOS + 4, "timezone": "auto",
                                                  "wind_speed_unit": "kmh"}, timeout=15)
        r.raise_for_status()
        return r.json()

    res, est = await asyncio.gather(modelo(), _estaciones(http, lat, lon), return_exceptions=True)
    if isinstance(res, BaseException):
        log.warning("ahora %s: %s %s", k, type(res).__name__, res)
        return hit[1] if hit else None
    out = resumir(res, est if isinstance(est, list) else [], ahora)
    if len(_cache) > 300:
        _cache.pop(next(iter(_cache)))
    _cache[k] = (time.time(), out)
    return out


async def _estaciones(http, lat: float, lon: float) -> list[dict]:
    """Estaciones a ≤ 15 km con lectura de las últimas MEDIDA_EDAD_MIN (con o sin lluvia)."""
    try:
        est = await sources.nearby(http, lat, lon, 15)
    except Exception:  # noqa: BLE001
        return []
    limite = datetime.now(timezone.utc) - timedelta(minutes=MEDIDA_EDAD_MIN)
    return [o for o in est if o.get("hora") and datetime.fromisoformat(o["hora"].replace("Z", "+00:00")) >= limite]


def _serie(d: dict, var: str) -> list[tuple[datetime, float]]:
    """(hora UTC, valor) de minutely_15 (las horas vienen en hora local del punto)."""
    m = d.get("minutely_15") or {}
    off = timedelta(seconds=d.get("utc_offset_seconds", 0))
    return [(datetime.fromisoformat(t).replace(tzinfo=timezone.utc) - off, v) for t, v in zip(m.get("time", []), m.get(var, [])) if v is not None]


def _en(serie: list[tuple[datetime, float]], cuando: datetime) -> float | None:
    """Valor del modelo a esa hora (interpolado entre los dos cuartos de hora que la rodean); None fuera de la serie."""
    for (t0, v0), (t1, v1) in zip(serie, serie[1:]):
        if t0 <= cuando <= t1:
            f = (cuando - t0).total_seconds() / max((t1 - t0).total_seconds(), 1)
            return v0 + (v1 - v0) * f
    return None


def medida(d: dict, estaciones: list[dict], ahora: datetime | None = None) -> dict | None:
    """Diferencia estación − modelo en temperatura (y humedad) a la hora de cada lectura, ponderada por cercanía (1/(1+km)²).
    Solo estaciones oficiales a ≤ MEDIDA_KM, con altitud conocida a ≤ MEDIDA_ALT_M de la del punto. None si no hay ninguna válida."""
    elev = d.get("elevation")
    ahora = ahora or datetime.now(timezone.utc)
    ts, hs = _serie(d, "temperature_2m"), _serie(d, "relative_humidity_2m")
    usadas, dt, dh = [], [], []
    for o in estaciones:
        if o.get("fuente") not in OFICIALES or o.get("temp_c") is None or (o.get("dist_km") or 99) > MEDIDA_KM or not o.get("hora"):
            continue
        alt = o.get("alt_m")
        if elev is None or alt is None or abs(alt - elev) > MEDIDA_ALT_M:
            continue
        cuando = datetime.fromisoformat(o["hora"].replace("Z", "+00:00"))
        if not timedelta(0) <= ahora - cuando <= timedelta(minutes=MEDIDA_EDAD_MIN):
            continue
        mod = _en(ts, cuando)
        if mod is None:
            continue
        w = 1 / (1 + (o.get("dist_km") or 0)) ** 2
        dt.append((o["temp_c"] + GRADIENTE_C_M * (alt - elev) - mod, w))
        mh = _en(hs, cuando)
        if o.get("humedad_pct") is not None and mh is not None:
            dh.append((o["humedad_pct"] - mh, w))
        usadas.append({"nombre": o.get("nombre") or o.get("id"), "fuente": o.get("fuente"), "dist_km": o.get("dist_km"),
                       "temp_c": o["temp_c"], "alt_m": alt, "hora": o["hora"], "hace_min": round((ahora - cuando).total_seconds() / 60)})
    if not dt:
        return None
    media = lambda xs: sum(v * w for v, w in xs) / sum(w for _, w in xs)  # noqa: E731
    dif_t = max(-MEDIDA_MAX_C, min(MEDIDA_MAX_C, media(dt)))
    dif_h = max(-25.0, min(25.0, media(dh))) if dh else None
    return {"dif_c": round(dif_t, 1), "dif_humedad": None if dif_h is None else round(dif_h), "estaciones": usadas[:3]}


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
    con_lluvia = [o for o in estaciones if o.get("lluvia_1h_mm") is not None
                  and datetime.fromisoformat(o["hora"].replace("Z", "+00:00")) >= (ahora or datetime.now(timezone.utc)) - timedelta(minutes=75)]
    midiendo = [o for o in con_lluvia if (o.get("lluvia_1h_mm") or 0) >= 0.2]
    llueve = bool(midiendo) and (midiendo[0].get("dist_km") or 99) <= 10
    c = d.get("current") or {}
    actual = {"temp_c": c.get("temperature_2m"), "sensacion_c": c.get("apparent_temperature"), "humedad_pct": c.get("relative_humidity_2m"),
              "viento_kmh": c.get("wind_speed_10m"), "racha_kmh": c.get("wind_gusts_10m"), "nubes_pct": c.get("cloud_cover"),
              "codigo": c.get("weather_code"), "es_de_dia": bool(c.get("is_day")), "hora": c.get("time"),
              "temp_modelo_c": c.get("temperature_2m"), "fuente": "modelo", "nota": "Del modelo (no hay estaciones oficiales cerca a altitud parecida)."}
    m = medida(d, estaciones, ahora)
    if m and actual["temp_c"] is not None:
        actual["temp_c"] = round(actual["temp_c"] + m["dif_c"], 1)
        if actual["sensacion_c"] is not None:
            actual["sensacion_c"] = round(actual["sensacion_c"] + m["dif_c"], 1)
        if m["dif_humedad"] is not None and actual["humedad_pct"] is not None:
            actual["humedad_pct"] = max(0, min(100, round(actual["humedad_pct"] + m["dif_humedad"])))
        e0 = m["estaciones"][0]
        n = len(m["estaciones"])
        actual |= {"fuente": "estaciones", "ajuste_c": m["dif_c"], "medida": m,
                   "nota": (f"Ajustada a lo que mide {e0['nombre']} ({e0['dist_km']} km)" if n == 1 else
                            f"Ajustada a lo que miden {n} estaciones cercanas (la más próxima, {e0['nombre']}, a {e0['dist_km']} km)")
                           + (f": el modelo daba {actual['temp_modelo_c']:.1f} °C." if abs(m['dif_c']) >= 0.5 else ".")}
    return {"actual": actual,
            "proximas_3h": pasos, "frase": frase(pasos, llueve) if pasos else None,
            "estaciones": [{"nombre": o.get("nombre") or o.get("id"), "fuente": o.get("fuente"), "dist_km": o.get("dist_km"),
                            "lluvia_1h_mm": o.get("lluvia_1h_mm"), "hora": o.get("hora")} for o in con_lluvia[:3]],
            "llueve_segun_estaciones": llueve,
            "metodo": "Lluvia cada 15 min de los modelos de alta resolución (ICON-D2, AROME) vía Open-Meteo, contrastada con lo medido en la "
                      "última hora por las estaciones oficiales a ≤ 15 km. Temperatura y humedad de ahora: el modelo más la diferencia "
                      "que tenía con las estaciones oficiales cercanas a la hora de su última lectura (llevada a la altitud del punto)."}
