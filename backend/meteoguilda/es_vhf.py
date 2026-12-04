"""VHF ahora: esporádica E con spots reales de PSKReporter y tropo por direcciones.

ESPORÁDICA E. Se piden a PSKReporter (retrieve.pskreporter.info) las recepciones de los últimos 15 min en 6 m, 4 m o 2 m: una sola descarga
COMPARTIDA por banda cada 5 min como mucho (lo que pide su servicio), y 15 min de espera si falla. De cada recepción con los dos locators se
saca la distancia; entre ~700 y 2400 km en 6/4 m (1000–2400 en 2 m) es el salto típico de Es y su PUNTO MEDIO es donde está la «nube» que
refleja. Se agrupan los puntos medios en cuadros de 2°×1° (locator de 4) y se mira desde tu QTH: una nube a 350–1150 km de ti te deja llegar
a estaciones al doble de distancia en ese rumbo. De la recepción más corta se estima la foEs (f / sec del ángulo de incidencia con la capa
a 110 km) y de ahí la MUF para 2000 km: si pasa de 144 MHz, el 2 m puede abrirse.

TROPO POR DIRECCIONES. El mismo gradiente de refractividad de radio.propagation_series en tu punto y en 8 puntos a 150 km (N, NE, E…),
en UNA consulta multipunto a Open-Meteo (caché de 3 h): dice hacia dónde hay super-refracción o conducto.

Todo orientativo: PSKReporter solo ve lo que alguien está escuchando en modos digitales (FT8 sobre todo)."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from datetime import datetime, timezone

import httpx
from defusedxml import ElementTree as ET
from fastapi import APIRouter, HTTPException, Query, Request

from . import openmeteo, radio
from .qc import haversine_km

log = logging.getLogger(__name__)
router = APIRouter()

PSK_URL = "https://retrieve.pskreporter.info/query"
BANDAS = {"6m": (50_000_000, 54_000_000), "4m": (69_900_000, 70_500_000), "2m": (144_000_000, 146_000_000)}
ES_KM = {"6m": (700, 2400), "4m": (800, 2400), "2m": (1000, 2400)}     # salto sencillo típico de Es por banda
DOBLE_MAX_KM = 4600                                                    # doble salto (solo 6 m)
VENTANA_S = 900                                                        # recepciones de los últimos 15 min
TTL_S = 300                                                            # una descarga por banda cada 5 min como mucho
ESPERA_FALLO_S = 900
GUARDAR_S = 1800                                                       # si la fuente cae, la última buena vale 30 min
ALTURA_ES_KM = 110
ALCANCE_NUBE_KM = (350, 1150)                                          # nube a esta distancia de ti: salto sencillo posible
ZONA_KM = 2500                                                         # nubes que «se ven» desde tu zona
CERCA_KM = 300
RUMBOS = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]
TROPO_KM = 150
TROPO_TTL_S = 3 * 3600

_spots: dict[str, dict] = {b: {"t": 0.0, "intento": 0.0, "lista": [], "error": None} for b in BANDAS}
_locks: dict[str, asyncio.Lock] = {}
_tropo: dict[tuple, tuple[float, dict]] = {}


def rumbo_texto(g: float) -> str:
    return RUMBOS[int(((g % 360) + 22.5) // 45) % 8]


# ---------- PSKReporter ----------
def leer_xml(texto: str | bytes) -> list[dict]:
    """Recepciones del XML de PSKReporter con los dos locators (de al menos 4 caracteres) y su distancia."""
    raiz = ET.fromstring(texto.encode() if isinstance(texto, str) else texto)
    out = []
    for r in raiz.iter("receptionReport"):
        a = r.attrib
        tx, rx = (a.get("senderLocator") or "").strip(), (a.get("receiverLocator") or "").strip()
        try:
            la1, lo1 = radio.from_locator(tx[:6] if len(tx) >= 6 else tx[:4])
            la2, lo2 = radio.from_locator(rx[:6] if len(rx) >= 6 else rx[:4])
            f = int(a.get("frequency") or 0)
            t = int(a.get("flowStartSeconds") or 0)
        except ValueError:
            continue
        out.append({"de": a.get("senderCallsign"), "a": a.get("receiverCallsign"), "de_loc": tx[:6], "a_loc": rx[:6],
                    "de_ll": (la1, lo1), "a_ll": (la2, lo2), "km": round(haversine_km(la1, lo1, la2, lo2)),
                    "mhz": round(f / 1e6, 3) if f else None, "modo": a.get("mode"), "snr": _int(a.get("sNR")), "t": t})
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


async def spots(http: httpx.AsyncClient, banda: str) -> dict:
    """Recepciones recientes de una banda, compartidas: como mucho una descarga cada 5 min (y 15 min de espera tras un fallo)."""
    c = _spots[banda]
    ahora = time.time()
    if ahora - c["t"] < TTL_S or ahora - c["intento"] < (ESPERA_FALLO_S if c["error"] else TTL_S):
        return c
    lock = _locks.setdefault(banda, asyncio.Lock())
    async with lock:
        if time.time() - c["t"] < TTL_S:
            return c
        c["intento"] = time.time()
        lo, hi = BANDAS[banda]
        params = {"frequency": f"{lo}-{hi}", "flowStartSeconds": -VENTANA_S, "rronly": 1, "noactive": 1, "nolocator": 0}
        if os.environ.get("PSKREPORTER_CONTACT"):
            params["appcontact"] = os.environ["PSKREPORTER_CONTACT"]
        try:
            r = await http.get(PSK_URL, params=params, timeout=30, headers={"User-Agent": "MeteoGuilda/1 (radioafición, caché compartida 5 min)"})
            r.raise_for_status()
            c.update(t=time.time(), lista=leer_xml(r.content), error=None)
        except (httpx.HTTPError, ET.ParseError, ValueError) as e:
            log.warning("PSKReporter %s: %s", banda, e)
            c["error"] = str(e)[:200]
            if time.time() - c["t"] > GUARDAR_S:
                c["lista"] = []
    return c


# ---------- geometría de la Es ----------
def punto_medio(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    d = haversine_km(a[0], a[1], b[0], b[1])
    return radio.destination(a[0], a[1], radio.bearing(a[0], a[1], b[0], b[1]), d / 2)


def sec_incidencia(d_km: float, h_km: float = ALTURA_ES_KM) -> float:
    """sec del ángulo de incidencia en una capa a h_km para un salto de d_km sobre la Tierra esférica."""
    R = radio.R_EARTH
    th = d_km / (2 * R)
    ap = math.sqrt(R ** 2 + (R + h_km) ** 2 - 2 * R * (R + h_km) * math.cos(th))
    s = min(0.9999, R * math.sin(th) / ap)
    return 1 / math.sqrt(1 - s * s)


def es_del_spot(s: dict, banda: str) -> str | None:
    lo, hi = ES_KM[banda]
    if lo <= s["km"] <= hi:
        return "sencillo"
    if banda == "6m" and hi < s["km"] <= DOBLE_MAX_KM:
        return "doble"
    return None


def analizar(lista: list[dict], banda: str, lat: float, lon: float, ahora: float | None = None, otras: dict[str, list[dict]] | None = None) -> dict:
    """De las recepciones de una banda, el estado de la Es para tu QTH: nubes (puntos medios agrupados), si alguna te sirve, hacia dónde y
    hasta dónde llegarías, recepciones cerca de ti, foEs y MUF estimadas. `otras`: recepciones de otras bandas (2 m) ya descargadas."""
    ahora = ahora or time.time()
    lo_es, hi_es = ES_KM[banda]
    caminos, nubes = [], {}
    for s in lista:
        tipo = es_del_spot(s, banda)
        if not tipo or ahora - s["t"] > VENTANA_S + TTL_S:
            continue
        # en doble salto hay dos nubes: a 1/4 y 3/4 del camino; con salto sencillo, en el medio
        if tipo == "sencillo":
            medios = [punto_medio(s["de_ll"], s["a_ll"])]
        else:
            rb = radio.bearing(*s["de_ll"], *s["a_ll"])
            medios = [radio.destination(*s["de_ll"], rb, s["km"] / 4), radio.destination(*s["de_ll"], rb, 3 * s["km"] / 4)]
        for m in medios:
            loc = radio.to_locator(m[0], m[1], 4)
            n = nubes.setdefault(loc, {"locator": loc, "lats": [], "lons": [], "spots": 0, "ultima": 0, "min_km": 99999})
            n["lats"].append(m[0])
            n["lons"].append(m[1])
            n["spots"] += 1
            n["ultima"] = max(n["ultima"], s["t"])
            n["min_km"] = min(n["min_km"], s["km"])
        caminos.append({**s, "tipo": tipo, "medio": medios[0]})
    lista_nubes = []
    for n in nubes.values():
        la, lo = sum(n["lats"]) / len(n["lats"]), sum(n["lons"]) / len(n["lons"])
        d = haversine_km(lat, lon, la, lo)
        if d > ZONA_KM:
            continue
        rb = radio.bearing(lat, lon, la, lo)
        alcanzable = ALCANCE_NUBE_KM[0] <= d <= ALCANCE_NUBE_KM[1]
        destino = radio.destination(lat, lon, rb, 2 * d)
        lista_nubes.append({"lat": round(la, 2), "lon": round(lo, 2), "locator": n["locator"], "spots": n["spots"],
                            "hace_min": max(0, round((ahora - n["ultima"]) / 60)), "dist_km": round(d), "rumbo": round(rb), "rumbo_texto": rumbo_texto(rb),
                            "alcanzable": alcanzable,
                            "alcance": {"lat": round(destino[0], 2), "lon": round(destino[1], 2), "locator": radio.to_locator(*destino, 4), "km": round(2 * d)}})
    lista_nubes.sort(key=lambda x: (not x["alcanzable"], -x["spots"], x["dist_km"]))
    cerca = [c for c in caminos if min(haversine_km(lat, lon, *c["de_ll"]), haversine_km(lat, lon, *c["a_ll"])) <= CERCA_KM]
    # foEs mínima que explica la recepción más exigente (la más corta en la frecuencia más alta) y MUF para 2000 km
    foes = max((c["mhz"] / sec_incidencia(c["km"]) for c in caminos if c["mhz"] and c["tipo"] == "sencillo"), default=None)
    muf = round(foes * sec_incidencia(2000)) if foes else None
    es_2m = []
    for s in (otras or {}).get("2m") or []:
        if es_del_spot(s, "2m") and ahora - s["t"] <= VENTANA_S + TTL_S and haversine_km(lat, lon, *punto_medio(s["de_ll"], s["a_ll"])) <= ZONA_KM:
            es_2m.append(s)
    posible_2m = banda == "2m" and bool(caminos) or bool(es_2m) or (muf is not None and muf >= 144)
    alcanzables = [n for n in lista_nubes if n["alcanzable"]]
    estado = "abierta" if alcanzables or cerca else "en_la_zona" if lista_nubes else "cerrada"
    caminos.sort(key=lambda c: haversine_km(lat, lon, *c["medio"]))
    return {"banda": banda, "estado": estado, "frase": frase(banda, estado, alcanzables, lista_nubes, cerca, muf, posible_2m),
            "nubes": lista_nubes[:20], "cerca_de_ti": len(cerca), "muf_estimada_mhz": muf, "foes_mhz": round(foes, 1) if foes else None, "posible_2m": posible_2m,
            "spots_2m_es": len(es_2m),
            "caminos": [{k: c[k] for k in ("de", "a", "de_loc", "a_loc", "km", "mhz", "modo", "snr", "tipo")} | {"hace_min": max(0, round((ahora - c["t"]) / 60))}
                        for c in caminos[:30]],
            "total_spots": len(lista), "spots_es": len(caminos), "rango_es_km": [lo_es, hi_es]}


def frase(banda: str, estado: str, alcanzables: list, nubes: list, cerca: list, muf: float | None, posible_2m: bool) -> str:
    if estado == "cerrada":
        return f"Sin esporádica E en {banda} cerca de ti ahora mismo (nada en los últimos 15 min de PSKReporter)."
    if alcanzables:
        n = alcanzables[0]
        t = (f"Esporádica E abierta en {banda}: nube hacia el {n['rumbo_texto']} (sobre {n['locator']}, a {n['dist_km']} km); "
             f"desde tu QTH podrías llegar hasta ~{n['alcance']['km']} km, hacia {n['alcance']['locator']}.")
        if len(alcanzables) > 1:
            t += " También hacia el " + ", ".join(dict.fromkeys(x["rumbo_texto"] for x in alcanzables[1:4])) + "."
    elif cerca:
        t = f"Hay estaciones a menos de {CERCA_KM} km de ti haciendo esporádica E en {banda} ahora."
    else:
        n = nubes[0]
        t = f"Esporádica E en {banda} en tu zona (nube sobre {n['locator']}, a {n['dist_km']} km al {n['rumbo_texto']}), pero no en el salto desde tu QTH."
    if muf and banda != "2m":
        t += f" MUF estimada para 2000 km: ~{muf:.0f} MHz."
    if posible_2m and banda != "2m":
        t += " ¡Atento al 2 m!"
    return t


# ---------- tropo por direcciones ----------
VARS_TROPO = ",".join(["temperature_2m", "relative_humidity_2m", "surface_pressure"] +
                      [f"{v}_{p}hPa" for p in (850, 700) for v in ("temperature", "relative_humidity", "geopotential_height")])


def resumen_serie(serie: list[dict]) -> dict | None:
    prox = serie[:24]
    if not prox:
        return None
    peor = min(prox, key=lambda s: s["gradient"])
    return {"ahora": prox[0], "peor_24h": peor}


def tropo_direcciones(datos: list[dict], lat: float, lon: float, puntos: list[tuple], now: datetime | None = None) -> dict:
    """datos: respuesta multipunto de Open-Meteo (el centro primero y luego los 8 rumbos)."""
    orden = {"normal": 0, "sub-refracción": 0, "super-refracción": 1, "conducto": 2}
    salida = []
    centro = None
    for d, (rb, la, lo) in zip(datos, puntos):
        try:
            r = resumen_serie(radio.propagation_series(d, now)["serie"])
        except (KeyError, TypeError):
            r = None
        if rb is None:
            centro = r
            continue
        salida.append({"rumbo": rb, "rumbo_texto": rumbo_texto(rb), "lat": round(la, 2), "lon": round(lo, 2), **(r or {"ahora": None, "peor_24h": None})})
    con = [s for s in salida if s["peor_24h"]]
    mejor = min(con, key=lambda s: s["peor_24h"]["gradient"]) if con else None
    nivel = orden.get(mejor["peor_24h"]["cat"], 0) if mejor else 0
    if not mejor:
        txt = "Sin datos de tropo por direcciones."
    elif nivel == 0:
        txt = "Tropo normal en todas direcciones en las próximas 24 h."
    else:
        hacia = [s["rumbo_texto"] for s in con if orden.get(s["peor_24h"]["cat"], 0) >= 1]
        txt = (f"Tropo: {mejor['peor_24h']['cat']} hacia el {mejor['rumbo_texto']} hacia las {mejor['peor_24h']['time'][11:16]} "
               f"(gradiente {mejor['peor_24h']['gradient']} N/km). Mejora hacia: {', '.join(hacia)}.")
    return {"locator": radio.to_locator(lat, lon), "radio_km": TROPO_KM, "centro": centro, "direcciones": salida,
            "mejor": {"rumbo": mejor["rumbo"], "rumbo_texto": mejor["rumbo_texto"], **mejor["peor_24h"]} if mejor else None, "frase": txt,
            "nota": "Gradiente de refractividad de los modelos en tu punto y a 150 km en 8 rumbos. Orientativo: los conductos finos se resuelven mal."}


async def tropo(http: httpx.AsyncClient, lat: float, lon: float) -> dict:
    k = (round(lat, 1), round(lon, 1))
    hit = _tropo.get(k)
    if hit and time.time() - hit[0] < TROPO_TTL_S:
        return hit[1]
    puntos = [(None, lat, lon)] + [(rb, *radio.destination(lat, lon, rb, TROPO_KM)) for rb in range(0, 360, 45)]
    r = await http.get(openmeteo.URL, params={"latitude": ",".join(f"{p[1]:.3f}" for p in puntos), "longitude": ",".join(f"{p[2]:.3f}" for p in puntos),
                                              "hourly": VARS_TROPO, "forecast_days": 2, "timezone": "auto"}, timeout=30)
    r.raise_for_status()
    datos = r.json()
    out = tropo_direcciones(datos if isinstance(datos, list) else [datos], lat, lon, puntos)
    if len(_tropo) > 300:
        _tropo.clear()
    _tropo[k] = (time.time(), out)
    return out


# ---------- API ----------
def _banda(b: str) -> str:
    b = b.strip().lower().replace(" ", "")
    if b not in BANDAS:
        raise HTTPException(422, "Banda no válida para esporádica E. Opciones: 6m, 4m, 2m")
    return b


async def estado_es(http: httpx.AsyncClient, lat: float, lon: float, banda: str) -> dict:
    tareas = [spots(http, banda)] + ([spots(http, "2m")] if banda != "2m" else [])
    res = await asyncio.gather(*tareas)
    c = res[0]
    otras = {"2m": res[1]["lista"]} if len(res) > 1 else None
    out = analizar(c["lista"], banda, lat, lon, otras=otras)
    return {**out, "locator": radio.to_locator(lat, lon), "actualizado": datetime.fromtimestamp(c["t"], timezone.utc).isoformat() if c["t"] else None,
            "fuente": "PSKReporter (recepciones de los últimos 15 min, caché compartida de 5 min)", "aviso_fuente": c["error"] if not c["t"] else None,
            "nota": "Solo se ve lo que alguien está escuchando en modos digitales (FT8 sobre todo): una banda «cerrada» puede tener aperturas sin spots."}


@router.get("/api/radio/es")
async def es(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), banda: str = "6m"):
    """Esporádica E ahora con spots reales de PSKReporter (6m, 4m o 2m): nubes (puntos medios de los saltos), si alguna te sirve desde tu QTH,
    hacia dónde y hasta dónde llegarías, recepciones cerca de ti, foEs y MUF estimadas y si el 2 m puede abrirse."""
    from .main import limit
    limit(request, "point")
    return await estado_es(request.app.state.http, lat, lon, _banda(banda))


@router.get("/api/radio/tropo")
async def tropo_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    """Tropo por direcciones: gradiente de refractividad en tu punto y a 150 km en 8 rumbos para las próximas 24 h, y hacia dónde mejora."""
    from .main import limit
    limit(request, "point")
    try:
        return await tropo(request.app.state.http, lat, lon)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Fuente de modelos no disponible: {e}") from e


@router.get("/api/radio/vhf")
async def vhf(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    """Resumen VHF de un vistazo: esporádica E en 6 m (y si el 2 m puede abrirse) y tropo por direcciones."""
    from .main import limit
    limit(request, "point")
    http = request.app.state.http
    e, t = await asyncio.gather(estado_es(http, lat, lon, "6m"), tropo(http, lat, lon), return_exceptions=True)
    if isinstance(e, Exception) and isinstance(t, Exception):
        raise HTTPException(502, "Fuentes de VHF no disponibles")
    return {"locator": radio.to_locator(lat, lon), "es": None if isinstance(e, Exception) else e, "tropo": None if isinstance(t, Exception) else t,
            "frase": " ".join(x["frase"] for x in (e, t) if not isinstance(x, Exception))}
