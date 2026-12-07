"""Montaña y nieve: el tiempo EN LA CUMBRE (a su altitud, no a la del valle), cota de nieve e isoterma de 0 °C hora a hora,
nieve nueva, viento y rachas en cresta, sensación térmica, nivel por hora y mejores franjas de día, y peligro de aludes.

TIEMPO. Open-Meteo con `elevation` = altitud de la cumbre (si no la das, la del modelo digital del terreno en ese punto, ~90 m):
la temperatura se corrige con la altura. Cota de nieve ≈ isoterma de 0 °C − 300 m cuando precipita (orientativo).

ALUDES. Boletín nivológico de AEMET (OpenData, con `AEMET_API_KEY`) para el Pirineo catalán y el navarro-aragonés: se da el texto
y el nivel de peligro europeo (1 débil … 5 muy fuerte) que se lee en él. Fuera de esas zonas, o sin clave, solo los enlaces a los boletines
oficiales. No sustituye al boletín: léelo entero antes de salir."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from . import aemet_limite, openmeteo

log = logging.getLogger(__name__)
router = APIRouter()

AEMET = "https://opendata.aemet.es/opendata/api/prediccion/especifica/nivologica/{area}"
ZONAS_ALUDES = {"0": {"nombre": "Pirineo catalán", "lat": (42.15, 42.95), "lon": (0.6, 3.3)},
                "1": {"nombre": "Pirineo navarro y aragonés", "lat": (42.3, 43.15), "lon": (-1.95, 0.6)}}
NIVELES = {1: "débil", 2: "limitado", 3: "notable", 4: "fuerte", 5: "muy fuerte"}
ENLACES = [{"nombre": "AEMET · boletín de peligro de aludes", "url": "https://www.aemet.es/es/eltiempo/prediccion/montana"},
           {"nombre": "ICGC · aludes en Cataluña", "url": "https://www.icgc.cat"},
           {"nombre": "Lauegi · Val d'Aran", "url": "https://www.lauegi.report"},
           {"nombre": "Avalanches.org · Europa", "url": "https://www.avalanches.org"}]
HORAS = ",".join(["temperature_2m", "apparent_temperature", "freezing_level_height", "snowfall", "snow_depth", "precipitation",
                  "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m", "cloud_cover", "weather_code"])
TTL_S = 3600
TTL_ALUDES_S = 3 * 3600
COTA_BAJO_ISOTERMA_M = 300
_cache: dict[tuple, tuple[float, dict]] = {}
_aludes: dict[str, tuple[float, dict | None]] = {}
RUMBOS = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]


def _rumbo(g):
    return None if g is None else RUMBOS[int(((g % 360) + 22.5) // 45) % 8]


def _v(h: dict, k: str, i: int):
    a = h.get(k)
    return a[i] if a and i < len(a) else None


# ---------- tiempo en la cumbre ----------
def evaluar_hora(x: dict, altitud: float | None) -> tuple[int, list[str]]:
    motivos, nivel = [], 0

    def sube(n, m):
        nonlocal nivel
        nivel = max(nivel, n)
        motivos.append(m)
    if x["racha_kmh"] is not None:
        if x["racha_kmh"] >= 70:
            sube(2, f"rachas de {x['racha_kmh']} km/h")
        elif x["racha_kmh"] >= 50:
            sube(1, f"rachas de {x['racha_kmh']} km/h")
    if x["sensacion_c"] is not None:
        if x["sensacion_c"] <= -20:
            sube(2, f"sensación de {x['sensacion_c']:.0f} °C")
        elif x["sensacion_c"] <= -10:
            sube(1, f"sensación de {x['sensacion_c']:.0f} °C")
    if x["nieve_cm"]:
        if x["nieve_cm"] >= 2:
            sube(2, f"nevando fuerte ({x['nieve_cm']:.1f} cm/h)")
        elif x["nieve_cm"] >= 0.3:
            sube(1, "nevando")
    elif x["lluvia_mm"] and x["lluvia_mm"] >= 0.5:
        sube(1, "precipitación")
    if x["tormenta"]:
        sube(2, "tormenta")
    return nivel, motivos


def construir(d: dict, altitud_pedida: float | None, ahora: datetime | None = None) -> dict:
    h = d["hourly"]
    k0 = openmeteo._start_index(d, ahora)
    alt = d.get("elevation") if altitud_pedida is None else altitud_pedida
    horas = []
    for i in range(k0, min(len(h["time"]), k0 + 72)):
        iso, prec, nieve = _v(h, "freezing_level_height", i), _v(h, "precipitation", i), _v(h, "snowfall", i)
        x = {"hora": h["time"][i], "temp_c": _v(h, "temperature_2m", i), "sensacion_c": _v(h, "apparent_temperature", i),
             "isoterma_m": None if iso is None else round(iso / 50) * 50,
             "cota_nieve_m": None if iso is None or not prec or prec < 0.1 else max(0, round((iso - COTA_BAJO_ISOTERMA_M) / 50) * 50),
             "nieve_cm": None if nieve is None else round(nieve, 1), "lluvia_mm": prec, "nieve_suelo_cm": None if _v(h, "snow_depth", i) is None else round(_v(h, "snow_depth", i) * 100),
             "viento_kmh": None if _v(h, "wind_speed_10m", i) is None else round(_v(h, "wind_speed_10m", i)),
             "racha_kmh": None if _v(h, "wind_gusts_10m", i) is None else round(_v(h, "wind_gusts_10m", i)),
             "viento_dir": _rumbo(_v(h, "wind_direction_10m", i)), "nubes_pct": _v(h, "cloud_cover", i), "tormenta": (_v(h, "weather_code", i) or 0) >= 95}
        x["nivel"], x["motivos"] = evaluar_hora(x, alt)
        x["helada"] = x["temp_c"] is not None and x["temp_c"] <= 0
        horas.append(x)
    dias: dict[str, dict] = {}
    for x in horas:
        dd = dias.setdefault(x["hora"][:10], {"fecha": x["hora"][:10], "tmin_c": None, "tmax_c": None, "sensacion_min_c": None, "racha_max_kmh": None,
                                              "nieve_cm": 0.0, "isoterma_min_m": None, "cota_nieve_min_m": None, "nivel": 0})
        for k, src, f in (("tmin_c", "temp_c", min), ("tmax_c", "temp_c", max), ("sensacion_min_c", "sensacion_c", min), ("racha_max_kmh", "racha_kmh", max),
                          ("isoterma_min_m", "isoterma_m", min), ("cota_nieve_min_m", "cota_nieve_m", min)):
            if x[src] is not None:
                dd[k] = x[src] if dd[k] is None else f(dd[k], x[src])
        dd["nieve_cm"] = round(dd["nieve_cm"] + (x["nieve_cm"] or 0), 1)
        dd["nivel"] = max(dd["nivel"], x["nivel"])
    return {"altitud_m": None if alt is None else round(alt), "altitud_del_modelo": altitud_pedida is None, "horas": horas, "dias": list(dias.values()),
            "ventanas": ventanas(horas), "nieve_72h_cm": round(sum(x["nieve_cm"] or 0 for x in horas), 1),
            "nieve_suelo_cm": horas[0]["nieve_suelo_cm"] if horas else None, "ahora": horas[0] if horas else None}


def ventanas(horas: list[dict], desde: int = 8, hasta: int = 18, minimo_h: int = 3) -> list[dict]:
    """Franjas de día (8–18 h) seguidas con nivel 0 de al menos 3 h."""
    out, cur = [], []

    def cerrar():
        if len(cur) >= minimo_h:
            out.append({"desde": cur[0]["hora"], "hasta": (datetime.fromisoformat(cur[-1]["hora"]) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                        "horas": len(cur), "temp_c": [min(x["temp_c"] for x in cur if x["temp_c"] is not None), max(x["temp_c"] for x in cur if x["temp_c"] is not None)]
                        if any(x["temp_c"] is not None for x in cur) else None,
                        "racha_max_kmh": max((x["racha_kmh"] for x in cur if x["racha_kmh"] is not None), default=None)})
    for x in horas:
        hh = int(x["hora"][11:13])
        if desde <= hh < hasta and x["nivel"] == 0 and (not cur or datetime.fromisoformat(x["hora"]) - datetime.fromisoformat(cur[-1]["hora"]) == timedelta(hours=1)):
            cur.append(x)
            continue
        cerrar()
        cur = [x] if desde <= hh < hasta and x["nivel"] == 0 else []
    cerrar()
    return out[:5]


# ---------- aludes ----------
def zona_aludes(lat: float, lon: float) -> str | None:
    for k, z in ZONAS_ALUDES.items():
        if z["lat"][0] <= lat <= z["lat"][1] and z["lon"][0] <= lon <= z["lon"][1]:
            return k
    return None


def nivel_del_texto(texto: str) -> int | None:
    """Nivel de peligro europeo más alto que se menciona en el boletín (por número junto a «peligro»/«nivel» o por su nombre)."""
    t = texto.lower()
    nums = [int(m) for m in re.findall(r"(?:peligro|nivel)[^0-9\n]{0,25}\(?([1-5])(?!\d)", t)]
    nombres = {"muy fuerte": 5, "fuerte": 4, "notable": 3, "limitado": 2, "débil": 1, "debil": 1}
    por_nombre = []
    for m in re.finditer(r"peligro[^.\n]{0,60}?\b(muy fuerte|fuerte|notable|limitado|d[ée]bil)\b", t):
        por_nombre.append(nombres[m.group(1)])
    todos = nums + por_nombre
    return max(todos) if todos else None


async def aludes(http: httpx.AsyncClient, lat: float, lon: float) -> dict:
    zona = zona_aludes(lat, lon)
    base = {"zona": None, "nivel": None, "nivel_texto": None, "texto": None, "fuente": None, "enlaces": ENLACES}
    if zona is None:
        return {**base, "nota": "Sin boletín de aludes de AEMET para este punto: consulta el oficial de tu macizo."}
    base["zona"] = ZONAS_ALUDES[zona]["nombre"]
    key = os.environ.get("AEMET_API_KEY")
    if not key:
        return {**base, "nota": "Sin clave de AEMET en este servidor: consulta el boletín en los enlaces."}
    hit = _aludes.get(zona)
    if hit and time.time() - hit[0] < TTL_ALUDES_S:
        return {**base, **(hit[1] or {})}
    try:
        r = await aemet_limite.get(http, AEMET.format(area=zona), headers={"api_key": key, "Accept": "application/json"}, timeout=15)
        meta = r.json()
        if meta.get("estado") != 200 or not meta.get("datos"):
            raise ValueError(meta.get("descripcion") or "sin datos")
        t = await http.get(meta["datos"], timeout=20)
        t.raise_for_status()
        try:
            texto = t.content.decode("utf-8")
        except UnicodeDecodeError:
            texto = t.content.decode("latin-1")
    except aemet_limite.Frenado:
        return {**base, **(hit[1] or {}), "nota": "AEMET limita las consultas ahora mismo: " + ("boletín guardado." if hit and hit[1] else "consulta los enlaces.")}
    except (httpx.HTTPError, ValueError) as e:
        log.warning("AEMET aludes %s: %s", zona, e)
        _aludes[zona] = (time.time() - TTL_ALUDES_S + 600, None)         # reintento en 10 min
        return {**base, "nota": "Boletín de AEMET no disponible ahora: consulta los enlaces."}
    n = nivel_del_texto(texto)
    out = {"nivel": n, "nivel_texto": NIVELES.get(n), "texto": re.sub(r"\s+\n", "\n", texto.strip())[:4000], "fuente": "AEMET OpenData (boletín nivológico)",
           "nota": "Nivel leído del texto del boletín (escala europea 1-5); léelo entero, puede variar por orientación y altitud."}
    _aludes[zona] = (time.time(), out)
    return {**base, **out}


# ---------- todo junto ----------
async def tiempo(http: httpx.AsyncClient, lat: float, lon: float, altitud: float | None) -> dict:
    k = (round(lat, 2), round(lon, 2), None if altitud is None else round(altitud / 25) * 25)
    hit = _cache.get(k)
    if hit and time.time() - hit[0] < TTL_S:
        return hit[1]
    p = {"latitude": lat, "longitude": lon, "hourly": HORAS, "forecast_days": 4, "timezone": "auto", "wind_speed_unit": "kmh"}
    if altitud is not None:
        p["elevation"] = round(altitud)
    r = await http.get(openmeteo.URL, params=p, timeout=30)
    r.raise_for_status()
    d = r.json()
    if len(_cache) > 500:
        _cache.clear()
    _cache[k] = (time.time(), d)
    return d


def frase(r: dict, al: dict | None) -> str:
    a = r.get("ahora")
    if not a:
        return "Sin datos de montaña para este punto."
    alt = f" a {r['altitud_m']} m" if r.get("altitud_m") is not None else ""
    partes = [f"Ahora{alt}: {a['temp_c']:.0f} °C (sensación {a['sensacion_c']:.0f} °C), viento {a['viento_kmh']} km/h del {a['viento_dir']} con rachas de {a['racha_kmh']}."
              if None not in (a["temp_c"], a["sensacion_c"], a["viento_kmh"], a["racha_kmh"]) else f"Ahora{alt}."]
    if a["isoterma_m"] is not None:
        partes.append(f"Isoterma de 0 °C a {a['isoterma_m']} m.")
    if r["nieve_72h_cm"] >= 1:
        cotas = [d["cota_nieve_min_m"] for d in r["dias"] if d["cota_nieve_min_m"] is not None]
        partes.append(f"Nieve nueva en 72 h: ~{r['nieve_72h_cm']:.0f} cm" + (f", cota mínima ~{min(cotas)} m." if cotas else "."))
    if r["ventanas"]:
        w = r["ventanas"][0]
        partes.append(f"Mejor franja: {w['desde'][8:10]}/{w['desde'][5:7]} de {w['desde'][11:16]} a {w['hasta'][11:16]}.")
    else:
        partes.append("Ninguna franja tranquila de día en 72 h.")
    if al and al.get("nivel"):
        partes.append(f"Peligro de aludes ({al['zona']}): {al['nivel']} – {al['nivel_texto']}.")
    return " ".join(partes)


async def parte(http: httpx.AsyncClient, lat: float, lon: float, altitud: float | None = None) -> dict:
    d, al = await asyncio.gather(tiempo(http, lat, lon, altitud), aludes(http, lat, lon), return_exceptions=True)
    if isinstance(d, Exception):
        raise d
    r = construir(d, altitud)
    al = None if isinstance(al, Exception) else al
    return {**r, "aludes": al, "frase": frase(r, al),
            "nota": "Tiempo a la altitud de la cumbre según los modelos (orientativo). La cota de nieve es la isoterma de 0 °C menos ~300 m. "
                    "Lee el boletín de aludes oficial y el parte de montaña antes de salir."}


# ---------- API ----------
@router.get("/api/montana")
async def montana(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), altitud: float | None = Query(None, ge=0, le=9000)):
    """Parte de montaña en la cumbre (a `altitud` m; sin ella, la del terreno): 72 h de temperatura, sensación, isoterma de 0 °C, cota de nieve,
    nieve nueva y en el suelo, viento y rachas; nivel por hora (0 bien, 1 precaución, 2 desaconsejado), resumen por día, mejores franjas
    de día y peligro de aludes (AEMET, en el Pirineo)."""
    from .main import limit
    limit(request, "point")
    try:
        r = await parte(request.app.state.http, lat, lon, altitud)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Fuente de modelos no disponible: {e}") from e
    return {"ubicacion": {"lat": lat, "lon": lon}, **r}


@router.get("/api/montana/aludes")
async def aludes_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    """Boletín de peligro de aludes para un punto: zona, nivel europeo (1-5) leído del boletín de AEMET, texto y enlaces oficiales."""
    from .main import limit
    limit(request, "point")
    return await aludes(request.app.state.http, lat, lon)
