"""Radio FM y DAB+: centros emisores de España y Francia, cobertura estimada, bloques DAB+, buscar una radio y sintonizarla por el
camino (dic-2026).

Datos (data/radiodifusion.json, preparado a partir de fuentes oficiales abiertas):
- España, FM local y municipal: MTDFP «Emisoras FM de ámbito local» y «de servicio público municipal»: frecuencia, p.r.a.,
  polarización, cota, altura y HEFM, con coordenadas.
- España, FM autonómica: MTDFP «Emisoras FM de servicio público autonómico» (Canal Sur, IB3, À Punt, Onda Madrid, EITB…): frecuencia
  y potencia, SIN coordenadas: se sitúan en el municipio del centro («ubic: municipio»).
- España, Catalunya Ràdio: centros emisores de la CCMA (transparència Generalitat) con sus 4 programas.
- España, RNE: MTDFP «Emisoras FM de RNE»: frecuencia y potencia, situadas en el municipio o en el centro conocido de mismo nombre.
- Francia: Arcom «Ma radio FM et DAB+»: cada emisor con su radio, frecuencia (o bloque DAB+), coordenadas, p.a.r. máxima, altura de
  antena y diagrama de radiación horizontal (atenuación por rumbo). Donde la Arcom no tiene el sitio, quedan los de la ANFR (sin frecuencias).
- Andorra: no hay datos abiertos oficiales de sus emisores; se dice así en vez de inventarlo.
- DAB+ en España: plan del MTDFP (redes estatales): FU-E bloque 11B (11D en Canarias) y MF-I/MF-II por provincia o isla.

Cobertura: línea de vista sobre el relieve (DEM, 24 rumbos, curvatura 4/3, receptor a 1,5 m) hasta un alcance según la potencia
(≈ 25·p.r.a.^¼ km, entre 10 y 100) EN CADA RUMBO cuando se conoce el diagrama (Francia); se calcula en segundo plano y se guarda
(tabla radiodifusion_cobertura, con una firma de los parámetros: si cambian los datos del centro, se recalcula).
Nunca lanza hacia fuera: sin base de datos, sin coberturas."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import unicodedata
from collections import deque
from functools import lru_cache
from importlib import resources

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import openmeteo, radio
from .db import pool

log = logging.getLogger("meteoguilda.radiodifusion")
POR_CICLO = 300           # coberturas por hora (relieve de mosaicos AWS, sin cuota)
PAUSA_S = 1
MAX_COLA = 200
_cola: deque[str] = deque()
_cob: dict[str, dict] | None = None          # sitio → {"anillo": [[lat, lon], …], "radio_km": x}

ANDORRA = (42.42, 1.40, 42.66, 1.79)
RED = {"local": "FM local", "municipal": "FM municipal", "rne": "RNE", "ccma": "Catalunya Ràdio (CCMA)", "aut": "FM autonómica", "fr": None}
BLOQUE_MHZ = {"5A": 174.928, "5B": 176.640, "5C": 178.352, "5D": 180.064, "6A": 181.936, "6B": 183.648, "6C": 185.360, "6D": 187.072,
              "7A": 188.928, "7B": 190.640, "7C": 192.352, "7D": 194.064,
              "12A": 223.936, "12B": 225.648, "12C": 227.360, "12D": 229.072, "13A": 230.784, "13B": 232.496, "13C": 234.208,
              "13D": 235.776, "13E": 237.488, "13F": 239.200,
              "8A": 195.936, "8B": 197.648, "8C": 199.360, "8D": 201.072, "9A": 202.928, "9B": 204.640, "9C": 206.352, "9D": 208.064,
              "10A": 209.936, "10B": 211.648, "10C": 213.360, "10D": 215.072, "11A": 216.928, "11B": 218.640, "11C": 220.352, "11D": 222.064}
# MF-I, MF-II por provincia (redes estatales, MTDFP)
DAB_PROV = {"a coruna": ("10A", "10D"), "alava": ("10D", "9D"), "albacete": ("10C", "8B"), "alicante": ("10A", "8A"), "almeria": ("9D", "10A"),
            "asturias": ("10C", "8D"), "avila": ("10D", "8D"), "badajoz": ("10C", "8D"), "barcelona": ("10A", "8A"), "burgos": ("9B", "8C"),
            "caceres": ("9D", "9C"), "cadiz": ("10C", "9C"), "cantabria": ("9A", "9D"), "castellon": ("10A", "10D"), "ciudad real": ("9D", "8A"),
            "cordoba": ("9C", "10D"), "cuenca": ("9C", "10D"), "girona": ("10C", "8C"), "granada": ("10C", "8C"), "guadalajara": ("10C", "10A"),
            "guipuzcoa": ("9B", "8D"), "huelva": ("9D", "10D"), "huesca": ("9A", "10A"), "jaen": ("9A", "10A"), "la rioja": ("10A", "8D"),
            "leon": ("10A", "10D"), "lleida": ("10D", "8B"), "lugo": ("8C", "8A"), "madrid": ("9D", "8A"), "malaga": ("9D", "8B"),
            "murcia": ("9C", "10D"), "navarra": ("10C", "8C"), "ourense": ("10C", "9D"), "palencia": ("10C", "8D"), "pontevedra": ("9C", "8D"),
            "salamanca": ("10C", "8C"), "segovia": ("10C", "10A"), "sevilla": ("9A", "8C"), "soria": ("9A", "10D"), "tarragona": ("10C", "8C"),
            "teruel": ("9A", "8B"), "toledo": ("9A", "10A"), "valencia": ("9A", "9D"), "valladolid": ("9A", "9D"), "vizcaya": ("10C", "10A"),
            "zamora": ("9B", "8D"), "zaragoza": ("9D", "8A"), "ceuta": ("9A", "8C"), "melilla": ("9A", "9C")}
# islas: (nombre, sur, oeste, norte, este, MF-I, MF-II)
DAB_ISLAS = [("Mallorca", 39.25, 2.30, 39.97, 3.50, "9D", "8B"), ("Menorca", 39.78, 3.78, 40.10, 4.35, "10D", "8C"),
             ("Ibiza y Formentera", 38.60, 1.15, 39.15, 1.65, "10C", "8C"), ("Lanzarote", 28.82, -13.90, 29.45, -13.30, "10C", "10A"),
             ("Fuerteventura", 28.00, -14.55, 28.78, -13.80, "10D", "8B"), ("Gran Canaria", 27.70, -15.85, 28.20, -15.35, "9C", "8A"),
             ("Tenerife", 27.98, -16.95, 28.60, -16.10, "10C", "8C"), ("Gomera", 27.98, -17.38, 28.23, -17.08, "9D", "8B"),
             ("La Palma", 28.43, -18.02, 28.88, -17.70, "10A", "8A"), ("Hierro", 27.62, -18.17, 27.87, -17.86, "10D", "9C")]
NOTA_COB = ("Cobertura estimada por línea de vista sobre el relieve (DEM ~90 m, curvatura 4/3, receptor a 1,5 m) hasta un alcance según "
            "la potencia. No cuenta edificios ni interferencias: dentro de la mancha lo normal es oírla bien con una radio corriente.")


def _norm(s: str | None) -> str:
    s = "".join(c for c in unicodedata.normalize("NFD", (s or "").lower()) if unicodedata.category(c) != "Mn")
    return s.split("/")[0].strip()


@lru_cache(maxsize=1)
def datos() -> dict:
    return json.loads(resources.files("meteoguilda").joinpath("data/radiodifusion.json").read_text())


@lru_cache(maxsize=1)
def _por_id() -> dict[str, dict]:
    return {s["id"]: s for s in datos()["sitios"]}


def km(la1: float, lo1: float, la2: float, lo2: float) -> float:
    p = math.pi / 180
    a = math.sin((la2 - la1) * p / 2) ** 2 + math.cos(la1 * p) * math.cos(la2 * p) * math.sin((lo2 - lo1) * p / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def _erp_max(s: dict) -> float:
    return max((e.get("erp_kw") or 0 for e in s.get("emisoras", [])), default=0) or max((d.get("erp_kw") or 0 for d in s.get("dab", [])), default=0)


def _rango(erp_kw: float) -> float:
    return round(min(max(25 * erp_kw ** 0.25, 15), 100), 1)


def alcance_km(s: dict) -> float:
    """Alcance máximo a probar (km): por la mayor p.r.a. conocida; sin potencia, por el tipo de sitio."""
    erp = _erp_max(s)
    if erp:
        return _rango(erp)
    if s.get("pais") == "FR":
        return 60.0 if (s.get("operador") in ("TDF", "TOWERCAST") or (s.get("n_fm") or 0) >= 3) else 30.0
    return 50.0 if any(e.get("red") == "ccma" for e in s.get("emisoras", [])) else 30.0


def alcance_rumbo(s: dict, az: float) -> float:
    """Alcance (km) en el rumbo az: con diagrama (erp_az, p.a.r. en kW cada 10°), según la potencia hacia ese lado."""
    pa = s.get("erp_az")
    if not pa:
        return alcance_km(s)
    i = int(round(az / 10)) % len(pa)
    return _rango(pa[i]) if pa[i] else 10.0


def firma(s: dict) -> str:
    """Huella de lo que decide la cobertura: si cambia (datos nuevos), la cobertura guardada deja de valer."""
    return f"{s['lat']:.4f},{s['lon']:.4f}|{s.get('ant_m')}|{alcance_km(s)}|{','.join(str(round(x, 2)) for x in s.get('erp_az') or [])}"


def nombre_emisora(e: dict) -> str:
    return e.get("nombre") or RED.get(e.get("red")) or "FM"


def tiene_dab(s: dict) -> bool:
    return bool(s.get("dab")) or (s.get("n_dab") or 0) > 0


def tiene_fm(s: dict) -> bool:
    return bool(s.get("emisoras")) or (s.get("n_fm") or 0) > 0


def calculable(s: dict) -> bool:
    return s.get("ubic") != "municipio"


FACTOR_ESTIMA = 0.6   # mientras no hay cobertura calculada: «probable» hasta el 60 % del alcance por potencia (y diagrama)


def estimada(s: dict, lat: float, lon: float, d: float | None = None) -> bool:
    """Estimación provisional (sin relieve) de si el centro llega al punto: cerca para su potencia en ese rumbo."""
    d = km(lat, lon, s["lat"], s["lon"]) if d is None else d
    if d < 3:
        return True
    return d <= FACTOR_ESTIMA * alcance_rumbo(s, radio.bearing(s["lat"], s["lon"], lat, lon))


def estado(s: dict, lat: float, lon: float, d: float | None = None, cob: dict | None = None) -> str:
    """«llega» / «no_llega» según la cobertura calculada; si aún no está: «probable» o «improbable» (estimación por distancia y
    potencia, sin relieve). Los centros situados solo por municipio nunca tienen cobertura: siempre estimación."""
    cob = coberturas() if cob is None else cob
    c = cob.get(s["id"])
    if c:
        return "llega" if dentro(lat, lon, c["anillo"]) else "no_llega"
    return "probable" if estimada(s, lat, lon, d) else "improbable"


ORDEN_ESTADO = {"llega": 0, "probable": 1, "improbable": 2, "no_llega": 3}


def _ficha(s: dict, cob: bool = True, desde: tuple[float, float] | None = None) -> dict:
    out = {"id": s["id"], "pais": s["pais"], "nombre": s.get("nombre"), "provincia": s.get("prov"), "lat": s["lat"], "lon": s["lon"],
           "ubicacion": s.get("ubic"), "cota_m": s.get("cota_m"), "altura_m": s.get("ant_m"), "hefm_m": s.get("hefm_m"),
           "operador": s.get("operador"), "alcance_km": alcance_km(s),
           "emisoras": [{"mhz": e["mhz"], "red": RED.get(e.get("red"), e.get("red")), "nombre": e.get("nombre"), "erp_kw": e.get("erp_kw"),
                         "pol": e.get("pol"), "rds": e.get("rds")} for e in s.get("emisoras", [])],
           "dab": [{"bloque": d["bloque"], "mhz": d.get("mhz") or BLOQUE_MHZ.get(d["bloque"]), "multiplex": d.get("mux"),
                    "radios": d.get("radios", [])} for d in s.get("dab", [])],
           "n_fm": len(s.get("emisoras", [])) or s.get("n_fm") or 0, "n_dab": len(s.get("dab", [])) or s.get("n_dab") or 0}
    if desde:
        out["dist_km"] = round(km(desde[0], desde[1], s["lat"], s["lon"]), 1)
    if cob:
        c = coberturas().get(s["id"])
        out["cobertura"] = c["anillo"] if c else None
    return out


# ---------- coberturas guardadas ----------
def coberturas() -> dict[str, dict]:
    """Coberturas guardadas que siguen valiendo para los datos actuales (misma firma; las antiguas sin firma solo en España)."""
    global _cob
    if _cob is None:
        try:
            with pool().connection() as con:
                filas = con.execute("SELECT sitio, anillo, radio_km, firma FROM radiodifusion_cobertura").fetchall()
        except Exception as e:  # noqa: BLE001
            log.info("coberturas FM: %s", e)
            return {}
        sitios = _por_id()
        _cob = {}
        for r in filas:
            st = sitios.get(r["sitio"])
            if st and (r["firma"] == firma(st) or (r["firma"] is None and st["pais"] == "ES")):
                _cob[r["sitio"]] = {"anillo": r["anillo"], "radio_km": r["radio_km"]}
    return _cob


def dentro(lat: float, lon: float, anillo: list[list[float]]) -> bool:
    """Punto en polígono (rayo), con el anillo en [[lat, lon], …]."""
    n, si = len(anillo), False
    for i in range(n):
        (y1, x1), (y2, x2) = anillo[i], anillo[i - 1]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / ((y2 - y1) or 1e-12) + x1:
            si = not si
    return si


async def calcular(http: httpx.AsyncClient, sid: str, azimuths: int = 24) -> dict | None:
    s = _por_id().get(sid)
    if not s or not calculable(s):
        return None
    rng = max(alcance_rumbo(s, 360 * a / azimuths) for a in range(azimuths)) if s.get("erp_az") else alcance_km(s)
    step = 2.0 if rng <= 30 else 4.0
    dists = [step * (j + 1) for j in range(int(rng / step))]
    pts = [(s["lat"], s["lon"])] + [radio.destination(s["lat"], s["lon"], 360 * a / azimuths, d) for a in range(azimuths) for d in dists]
    elev = await openmeteo.elevations(pts, http)
    tx, rest = elev[0], elev[1:]
    h = float(s.get("ant_m") or 30)
    lim = [min(radio.radial_limit(tx, h, dists, rest[a * len(dists):(a + 1) * len(dists)], max_gap=1), alcance_rumbo(s, 360 * a / azimuths))
           for a in range(azimuths)]
    anillo = [[round(la, 4), round(lo, 4)] for la, lo in radio.coverage_ring(s["lat"], s["lon"], lim)]
    media = round(sum(lim) / len(lim), 1)
    with pool().connection() as con:
        con.execute("INSERT INTO radiodifusion_cobertura (sitio, anillo, radio_km, firma) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (sitio) DO UPDATE SET anillo = EXCLUDED.anillo, radio_km = EXCLUDED.radio_km, firma = EXCLUDED.firma, "
                    "calculada_at = now()", [sid, json.dumps(anillo), media, firma(s)])
    coberturas()[sid] = {"anillo": anillo, "radio_km": media}
    return {"id": sid, "radio_medio_km": media, "max_km": round(max(lim), 1)}


def encolar(ids: list[str]) -> int:
    n = 0
    for i in ids:
        if i not in _cola and len(_cola) < MAX_COLA:
            _cola.appendleft(i)
            n += 1
    return n


def _pendientes(n: int) -> list[str]:
    hechos = coberturas()
    orden = sorted((s for s in datos()["sitios"] if calculable(s) and s["id"] not in hechos),
                   key=lambda s: (s["pais"] != "ES", -(len(s.get("emisoras", [])) or s.get("n_fm") or 0) - (s.get("n_dab") or 0)))
    return [s["id"] for s in orden[:n]]


async def cola_loop(http: httpx.AsyncClient, cada_s: float = 20, por_vuelta: int = 6):
    """Carril rápido: lo que alguien acaba de mirar (mapa, punto, búsqueda, ruta) se calcula en segundos, no en la vuelta horaria."""
    while True:
        try:
            hechos = 0
            while _cola and hechos < por_vuelta:
                sid = _cola.popleft()
                if sid in coberturas():
                    continue
                try:
                    if await calcular(http, sid):
                        hechos += 1
                except Exception as e:  # noqa: BLE001
                    log.info("cobertura FM %s: %s %s", sid, type(e).__name__, e)
                await asyncio.sleep(PAUSA_S)
        except Exception as e:  # noqa: BLE001
            log.info("cola de coberturas FM: %s", e)
        await asyncio.sleep(cada_s)


async def rellenar(http: httpx.AsyncClient, n: int = POR_CICLO) -> int:
    """Calcula hasta n coberturas: primero lo que se mira en el mapa, luego España y los sitios con más emisoras."""
    if not coberturas() and _cob is None:
        return 0
    hechos, resto = 0, await asyncio.to_thread(_pendientes, n)
    while hechos < n and (_cola or resto):
        sid = _cola.popleft() if _cola else resto.pop(0)
        if sid in coberturas():
            continue
        try:
            if await calcular(http, sid):
                hechos += 1
        except Exception as e:  # noqa: BLE001
            log.info("cobertura FM %s: %s %s", sid, type(e).__name__, e)
        await asyncio.sleep(PAUSA_S)
    return hechos


# ---------- consultas ----------
def mapa(bbox: tuple[float, float, float, float], tipo: str = "fm", limite: int = 600) -> dict:
    s_, w, n_, e = bbox
    sel = [s for s in datos()["sitios"] if s_ <= s["lat"] <= n_ and w <= s["lon"] <= e
           and (tipo == "todos" or (tipo == "dab" and tiene_dab(s)) or (tipo == "fm" and tiene_fm(s)))]
    sel.sort(key=lambda s: -(len(s.get("emisoras", [])) or s.get("n_fm") or 0) - (s.get("n_dab") or 0))
    sel = sel[:limite]
    fichas = [_ficha(s) for s in sel]
    faltan = [f["id"] for f in fichas if not f["cobertura"] and f["ubicacion"] != "municipio"]
    andorra = s_ <= ANDORRA[2] and n_ >= ANDORRA[0] and w <= ANDORRA[3] and e >= ANDORRA[1]
    return {"sitios": fichas, "total": len(fichas), "con_cobertura": sum(1 for f in fichas if f["cobertura"]), "_faltan": faltan,
            "sin_calcular": len(faltan), "nota": NOTA_COB + (" Francia: emisores de la Arcom (radio, frecuencia, potencia y diagrama); los "
                                                              "sitios solo de la ANFR no dicen qué emiten."
                                                              if any(f["pais"] == "FR" for f in fichas) else "")
            + (" Andorra: no hay datos abiertos oficiales de sus emisores." if andorra else "")}


def punto(lat: float, lon: float, mhz: float | None = None, km_max: float = 120) -> dict:
    """Qué centros llegan aquí (cobertura estimada), los cercanos y, si se da mhz, quién emite en esa frecuencia por la zona."""
    cerca = []
    for s in datos()["sitios"]:
        if abs(s["lat"] - lat) > km_max / 111 or abs(s["lon"] - lon) > km_max / 70:
            continue
        d = km(lat, lon, s["lat"], s["lon"])
        if d <= km_max:
            cerca.append((d, s))
    cerca.sort(key=lambda x: x[0])
    cob = coberturas()
    llegan = [s for _, s in cerca if s["id"] in cob and dentro(lat, lon, cob[s["id"]]["anillo"])]
    oir: dict[float, dict] = {}
    for s in llegan:
        for e in s.get("emisoras", []):
            oir.setdefault(e["mhz"], {"mhz": e["mhz"], "red": RED.get(e.get("red"), e.get("red")), "nombre": e.get("nombre"),
                                      "rds": e.get("rds"), "centro": s.get("nombre"), "sitio": s["id"],
                                      "dist_km": round(km(lat, lon, s["lat"], s["lon"]), 1)})
    bloques: dict[str, dict] = {}
    for s in llegan:
        for d in s.get("dab", []):
            b = bloques.setdefault(d["bloque"], {"bloque": d["bloque"], "mhz": d.get("mhz") or BLOQUE_MHZ.get(d["bloque"]),
                                                 "multiplex": d.get("mux"), "radios": [], "centro": s.get("nombre")})
            b["radios"] = sorted(set(b["radios"]) | set(d.get("radios", [])))
    probables: dict[float, dict] = {}
    for d, s in cerca:
        if s["id"] in cob or not estimada(s, lat, lon, d):
            continue
        for e in s.get("emisoras", []):
            if e["mhz"] not in oir:
                probables.setdefault(e["mhz"], {"mhz": e["mhz"], "red": RED.get(e.get("red"), e.get("red")), "nombre": e.get("nombre"),
                                                "rds": e.get("rds"), "centro": s.get("nombre"), "sitio": s["id"], "dist_km": round(d, 1),
                                                "estado": "probable", "ubicacion": s.get("ubic")})
    for x in oir.values():
        x["estado"] = "llega"
    out = {"llegan": [_ficha(s, False, (lat, lon)) for s in llegan][:20], "frecuencias": sorted(oir.values(), key=lambda x: x["mhz"]),
           "probables": sorted(probables.values(), key=lambda x: x["mhz"])[:40],
           "dab": sorted(bloques.values(), key=lambda b: b["mhz"] or 0),
           "cercanos": [_ficha(s, False, (lat, lon)) for _, s in cerca[:12]],
           "sin_calcular": sum(1 for _, s in cerca[:40] if s["id"] not in cob and calculable(s)),
           "_faltan": [s["id"] for _, s in cerca[:40] if s["id"] not in cob and calculable(s)][:20],
           "en_andorra": ANDORRA[0] <= lat <= ANDORRA[2] and ANDORRA[1] <= lon <= ANDORRA[3], "nota": NOTA_COB}
    if mhz:
        out["en_esa_frecuencia"] = [{**_ficha(s, False, (lat, lon)), "emisoras": [x for x in _ficha(s, False)["emisoras"] if abs(x["mhz"] - mhz) < 0.06]}
                                    for _, s in cerca if any(abs(e["mhz"] - mhz) < 0.06 for e in s.get("emisoras", []))][:8]
    return out


def _isla(lat: float, lon: float):
    return next((i for i in DAB_ISLAS if i[1] <= lat <= i[3] and i[2] <= lon <= i[4]), None)


def provincia(lat: float, lon: float) -> str | None:
    """Provincia española aproximada: la del centro emisor español con provincia más cercano (≤ 60 km)."""
    best = min(((km(lat, lon, s["lat"], s["lon"]), s) for s in datos()["sitios"] if s["pais"] == "ES" and s.get("prov")),
               key=lambda x: x[0], default=None)
    return best[1]["prov"] if best and best[0] <= 60 else None


def _prov_dab(p: str | None):
    n = _norm(p)
    alias = {"illes balears": None, "gipuzkoa": "guipuzcoa", "bizkaia": "vizcaya", "araba": "alava", "valencia": "valencia",
             "alicante": "alicante", "castellon": "castellon", "coruna (a)": "a coruna", "rioja (la)": "la rioja", "a coruna": "a coruna"}
    n = alias.get(n, n)
    return (n, DAB_PROV[n]) if n in DAB_PROV else (None, None)


def dab(lat: float, lon: float) -> dict:
    """Bloques DAB+ de las redes estatales que tocan aquí (España) o centros DAB+ cercanos (Francia)."""
    if ANDORRA[0] <= lat <= ANDORRA[2] and ANDORRA[1] <= lon <= ANDORRA[3]:
        return {"pais": "AD", "bloques": [], "nota": "Andorra no publica datos abiertos de DAB+; desde las zonas altas pueden llegar los "
                                                     "múltiplex de Catalunya (Lleida) y de Francia (Ariège, Pyrénées-Orientales)."}
    cerca = sorted(((km(lat, lon, s["lat"], s["lon"]), s) for s in datos()["sitios"]
                    if abs(s["lat"] - lat) < 1.2 and abs(s["lon"] - lon) < 1.6), key=lambda x: x[0])
    es = next((d for d, s in cerca if s["pais"] == "ES"), 1e9)
    fr = next((d for d, s in cerca if s["pais"] == "FR"), 1e9)
    if fr < es and (lat > 42.3 or fr < 15):
        sitios_dab = [(d, s) for d, s in cerca if tiene_dab(s)][:12]
        cob = coberturas()
        bloques: dict[str, dict] = {}
        for d, s in sitios_dab:
            st = estado(s, lat, lon, d, cob)
            for b in s.get("dab", []):
                x = bloques.setdefault(b["bloque"], {"bloque": b["bloque"], "mhz": b.get("mhz") or BLOQUE_MHZ.get(b["bloque"]),
                                                     "multiplex": b.get("mux"), "radios": set(), "centro": s.get("nombre"),
                                                     "dist_km": round(d, 1), "llega": False, "estado": st})
                x["radios"] |= set(b.get("radios", []))
                x["llega"] = x["llega"] or st == "llega"
                x["estado"] = min(x["estado"], st, key=ORDEN_ESTADO.get)
        lista = sorted(({**b, "radios": sorted(b["radios"])} for b in bloques.values()),
                       key=lambda b: (ORDEN_ESTADO[b["estado"]], b["dist_km"]))
        return {"pais": "FR", "bloques": lista, "centros_dab": [_ficha(s, False, (lat, lon)) for _, s in sitios_dab][:10],
                "nota": "Francia: múltiplex DAB+ de los emisores cercanos según la Arcom, con las radios de cada uno; «llega» si su "
                        "cobertura estimada te alcanza («probable»: aún sin calcular, por distancia y potencia). Busca el bloque en una radio DAB+ («escaneo»)."}
    isla = _isla(lat, lon)
    if isla:
        zona, (m1, m2) = isla[0], (isla[5], isla[6])
    else:
        zona, b = _prov_dab(provincia(lat, lon))
        m1, m2 = b if b else (None, None)
    canarias = lat < 29.6 and lon < -13
    fue = "11D" if canarias else "11B"
    bloques = [{"red": "FU-E", "bloque": fue, "mhz": BLOQUE_MHZ[fue], "ambito": "estatal, red de frecuencia única"}]
    if m1:
        bloques += [{"red": "MF-I", "bloque": m1, "mhz": BLOQUE_MHZ[m1], "ambito": "estatal, desconexión provincial"},
                    {"red": "MF-II", "bloque": m2, "mhz": BLOQUE_MHZ[m2], "ambito": "estatal, desconexión provincial"}]
    return {"pais": "ES", "zona": zona.title() if zona and not isla else zona, "bloques": bloques,
            "nota": "Plan de las redes estatales de radio digital (MTDFP). Con el RD 958/2026 el DAB+ arranca de verdad: RTVE debe "
                    "cubrir el 80 % de la población en 30 meses; en muchas zonas aún no hay señal. Busca estos bloques en una radio DAB+ "
                    "(«escaneo» o «autotune»). Las redes autonómicas y locales tienen otros bloques."}


def _clave(n: str | None) -> str:
    """Nombre de radio para comparar: sin acentos, mayúsculas, espacios ni signos («Ràdio 4» = «radio4»)."""
    return "".join(c for c in _norm(n) if c.isalnum())


@lru_cache(maxsize=1)
def _indice() -> dict[str, list[tuple[dict, dict, str]]]:
    """clave de radio → [(sitio, emisión, "fm"|"dab")]."""
    idx: dict[str, list] = {}
    for s in datos()["sitios"]:
        for e in s.get("emisoras", []):
            idx.setdefault(_clave(nombre_emisora(e)), []).append((s, e, "fm"))
        for d in s.get("dab", []):
            for r in d.get("radios", []):
                idx.setdefault(_clave(r), []).append((s, {"bloque": d["bloque"], "mhz": d.get("mhz") or BLOQUE_MHZ.get(d["bloque"]),
                                                          "nombre": r, "mux": d.get("mux")}, "dab"))
    return idx


@lru_cache(maxsize=1)
def _nombres() -> dict[str, str]:
    """clave → nombre bonito (el más frecuente)."""
    out: dict[str, dict[str, int]] = {}
    for s in datos()["sitios"]:
        for e in s.get("emisoras", []):
            n = nombre_emisora(e); out.setdefault(_clave(n), {}).setdefault(n, 0); out[_clave(n)][n] += 1
        for d in s.get("dab", []):
            for r in d.get("radios", []):
                out.setdefault(_clave(r), {}).setdefault(r, 0); out[_clave(r)][r] += 1
    return {k: max(v, key=v.get) for k, v in out.items()}


# Nombres con los que la gente busca una red que los datos oficiales guardan con otro nombre
ALIAS = {"radionacional": "rne", "radionacionaldeespana": "rne", "rtve": "rne", "radionacionalespana": "rne"}


def coincidencias(q: str) -> list[str]:
    """Claves de radio que encajan con lo escrito: exacta (o un alias), luego empieza por, luego contiene."""
    k = _clave(q)
    if not k:
        return []
    claves = _nombres()
    if ALIAS.get(k) in claves:
        return [ALIAS[k]]
    if k in claves:
        return [k]
    emp = sorted(c for c in claves if c.startswith(k))
    return emp or sorted(c for c in claves if k in c)[:20]


def buscar(q: str, lat: float | None = None, lon: float | None = None, km_max: float = 150, limite: int = 12) -> dict:
    """Dónde y en qué frecuencia se oye una radio: FM y DAB+, de la más cercana a la más lejana; «llega» si su cobertura te alcanza."""
    cob = coberturas()
    radios, faltan = [], set()
    for k in coincidencias(q)[:limite]:
        fm, dab_ = [], {}
        for s, e, tipo in _indice().get(k, []):
            d = km(lat, lon, s["lat"], s["lon"]) if lat is not None and lon is not None else None
            if d is not None and d > km_max:
                continue
            st = estado(s, lat, lon, d, cob) if d is not None else None
            llega = st == "llega"
            if st in ("probable", "improbable") and calculable(s) and d is not None and d < 80:
                faltan.add(s["id"])
            if tipo == "fm":
                fm.append({"mhz": e["mhz"], "centro": s.get("nombre"), "sitio": s["id"], "pais": s["pais"], "rds": e.get("rds"),
                           "erp_kw": e.get("erp_kw"), "dist_km": round(d, 1) if d is not None else None, "llega": llega,
                           "estado": st, "ubicacion": s.get("ubic")})
            else:
                x = dab_.setdefault(e["bloque"], {"bloque": e["bloque"], "mhz": e["mhz"], "multiplex": e.get("mux"), "centro": s.get("nombre"),
                                                  "dist_km": round(d, 1) if d is not None else None, "llega": False, "estado": st})
                x["llega"] = x["llega"] or llega
                if st and x["estado"]:
                    x["estado"] = min(x["estado"], st, key=ORDEN_ESTADO.get)
        orden = (lambda x: (ORDEN_ESTADO.get(x["estado"], 4), x["dist_km"] if x["dist_km"] is not None else 0, x["mhz"]))
        fm.sort(key=orden)
        if fm or dab_:
            todos = fm + list(dab_.values())
            radios.append({"radio": _nombres()[k], "fm": fm[:15], "dab": sorted(dab_.values(), key=orden)[:6],
                           "llega_aqui": any(x["llega"] for x in todos),
                           "probable_aqui": not any(x["llega"] for x in todos) and any(x["estado"] == "probable" for x in todos)})
    radios.sort(key=lambda r: (not r["llega_aqui"], not r["probable_aqui"], min([x["dist_km"] or 0 for x in r["fm"]] or [999])))
    encolar(sorted(faltan)[:30])
    return {"consulta": q, "radios": radios,
            "nota": "Frecuencias de la Arcom (Francia), del MTDFP y la CCMA (España). Las FM locales españolas no traen el nombre de la "
                    "radio: búscalas por frecuencia en «Qué se oye aquí». «estado»: llega / no_llega (cobertura calculada) o "
                    "probable / improbable (aún sin calcular: estimación por distancia y potencia; se calcula en unos minutos)."}


def sintonizar(coords: list[tuple[float, float]], q: str | None, paso_km: float = 5) -> dict:
    """Radio por el camino: con `q`, en qué frecuencia oír esa radio en cada tramo (y dónde cambiar); sin `q`, qué radios se oyen
    en más parte del recorrido. Solo cuenta lo que llega según la cobertura estimada; encola las que faltan."""
    from .radio_practica import muestras
    ms = muestras(coords, paso_km)
    cob = coberturas()
    faltan: set[str] = set()
    claves = coincidencias(q)[:1] if q else None
    if q and not claves:
        return {"consulta": q, "encontrada": False, "tramos": [], "cambios": [], "cobertura_pct": 0,
                "nota": "No conozco ninguna radio con ese nombre en España ni en Francia."}
    cand = _indice().get(claves[0], []) if claves else None
    tramos, cuenta = [], {}
    for kmr, la, lo in ms:
        if cand is not None:
            mejor = None
            for s, e, tipo in cand:
                if tipo != "fm" or abs(s["lat"] - la) > 1.3 or abs(s["lon"] - lo) > 1.8:
                    continue
                d = km(la, lo, s["lat"], s["lon"])
                if s["id"] not in cob:
                    if calculable(s):
                        faltan.add(s["id"])
                    if not estimada(s, la, lo, d):
                        continue
                    cand_ = (1, d, s, e)          # provisional: peor que cualquier cobertura calculada
                elif dentro(la, lo, cob[s["id"]]["anillo"]):
                    cand_ = (0, d, s, e)
                else:
                    continue
                if not mejor or cand_[:2] < mejor[:2]:
                    mejor = cand_
            tramos.append({"km": kmr, "lat": round(la, 4), "lon": round(lo, 4), "mhz": mejor[3]["mhz"] if mejor else None,
                           "centro": mejor[2].get("nombre") if mejor else None, "rds": mejor[3].get("rds") if mejor else None,
                           "estimado": bool(mejor and mejor[0] == 1)})
        else:
            vistas = set()
            for s in datos()["sitios"]:
                if abs(s["lat"] - la) > 1.3 or abs(s["lon"] - lo) > 1.8:
                    continue
                if s["id"] not in cob:
                    if calculable(s) and km(la, lo, s["lat"], s["lon"]) < 60:
                        faltan.add(s["id"])
                    continue
                if dentro(la, lo, cob[s["id"]]["anillo"]):
                    vistas |= {_clave(nombre_emisora(e)) for e in s.get("emisoras", []) if e.get("nombre") or e.get("red") in ("rne", "ccma", "aut")}
            for k in vistas:
                cuenta[k] = cuenta.get(k, 0) + 1
            tramos.append({"km": kmr, "n_radios": len(vistas)})
    encolar(sorted(faltan)[:60])
    total = ms[-1][0] if ms else 0
    if cand is None:
        top = sorted(cuenta.items(), key=lambda x: -x[1])[:20]
        return {"distancia_km": total, "radios": [{"radio": _nombres().get(k, k), "pct_ruta": round(100 * n / len(ms))} for k, n in top],
                "tramos": tramos, "sin_calcular": len(faltan),
                "nota": "Radios con nombre conocido que llegan en más parte del camino (cobertura estimada). "
                        + (f"{len(faltan)} centros cercanos aún sin cobertura calculada." if faltan else "")}
    cambios = []
    for t in tramos:
        if cambios and cambios[-1]["mhz"] == t["mhz"]:
            cambios[-1]["hasta_km"] = t["km"]
        else:
            cambios.append({"desde_km": t["km"], "hasta_km": t["km"], "mhz": t["mhz"], "centro": t["centro"], "rds": t.get("rds")})
    con = sum(1 for t in tramos if t["mhz"])
    est = sum(1 for t in tramos if t["mhz"] and t.get("estimado"))
    return {"consulta": q, "radio": _nombres()[claves[0]], "encontrada": True, "distancia_km": total,
            "cobertura_pct": round(100 * con / len(tramos)) if tramos else 0,
            "estimado_pct": round(100 * est / len(tramos)) if tramos else 0, "cambios": cambios, "tramos": tramos,
            "dab": sorted({(e["bloque"], e["mhz"]) for _, e, t in cand if t == "dab"}),
            "sin_calcular": len(faltan),
            "nota": "Frecuencia del centro más cercano cuya cobertura estimada llega a cada tramo; «mhz: null» = sin cobertura conocida. "
                    "Con RDS-AF la radio del coche cambia sola entre frecuencias de la misma red."
                    + (f" {len(faltan)} centros aún sin cobertura calculada: esos tramos van con una estimación por distancia y "
                       "potencia («estimado») y se afinan en unos minutos." if faltan else "")}


# ---------- memorias FM para la radio (CHIRP) ----------
CHIRP_FM_COLS = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq", "DtcsCode", "DtcsPolarity",
                 "RxDtcsCode", "CrossMode", "Mode", "TStep", "Skip", "Power", "Comment", "URCALL", "RPT1CALL", "RPT2CALL", "DVCODE"]


def memorias_fm(lat: float, lon: float, radios: list[str] | None = None, km_max: float = 80, limite: int = 60) -> dict:
    """Frecuencias de radio FM para programar en la emisora o el receptor: de las radios pedidas, la que llega aquí (o la más
    cercana); sin radios, todas las que se oyen aquí según la cobertura estimada."""
    filas, vistas = [], set()
    if radios:
        for q in radios[:30]:
            b = buscar(q, lat, lon, km_max, 1)
            if not b["radios"]:
                continue
            r = b["radios"][0]
            fm = [x for x in r["fm"] if x["llega"]][:2] or [x for x in r["fm"] if x["estado"] == "probable"][:1] or r["fm"][:1]
            for x in fm:
                if x["mhz"] in vistas:
                    continue
                vistas.add(x["mhz"])
                filas.append({"radio": r["radio"], "mhz": x["mhz"], "rds": x.get("rds"), "centro": x.get("centro"),
                              "dist_km": x.get("dist_km"), "llega": x["llega"], "estado": x["estado"]})
    else:
        p = punto(lat, lon)
        p.pop("_faltan", None)
        for x in p["frecuencias"] + p["probables"]:
            filas.append({"radio": x.get("nombre") or x.get("red") or "FM", "mhz": x["mhz"], "rds": x.get("rds"),
                          "centro": x.get("centro"), "dist_km": x.get("dist_km"), "llega": x["estado"] == "llega", "estado": x["estado"]})
    filas = sorted(filas, key=lambda f: f["mhz"])[:limite]
    return {"frecuencias": filas, "total": len(filas),
            "nota": "Canales de solo recepción (WFM, sin transmisión). Frecuencias oficiales y cobertura estimada: puede que alguna "
                    "no se oiga dentro de casa o en valles."}


def _nombre_canal(f: dict) -> str:
    """Nombre de 8 caracteres para la memoria: el RDS, el de la radio o, en las FM locales sin nombre, «L 88.1»."""
    n = (f.get("rds") or f.get("radio") or "FM").strip()
    if n.lower() in ("fm local", "fm", "local"):
        return f"L {f['mhz']:.1f}"
    return unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode()[:8].upper() or "FM"


def chirp_fm_csv(filas: list[dict]) -> str:
    import csv
    import io
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CHIRP_FM_COLS)
    for n, f in enumerate(filas):
        w.writerow([n, _nombre_canal(f), f"{f['mhz']:.6f}", "off", "0.000000", "", "88.5", "88.5", "023", "NN", "023", "Tone->Tone",
                    "WFM", "50.00", "", "", " ".join(str(x) for x in (f.get("radio"), f.get("centro")) if x)[:60], "", "", "", ""])
    return out.getvalue()


def compactar(r: dict) -> dict:
    """Ruta para el modo coche, sin conexión: puntos [lat, lon, MHz|null] y cambios, sin el resto."""
    if not r.get("encontrada"):
        return r
    return {"radio": r["radio"], "encontrada": True, "distancia_km": r["distancia_km"], "cobertura_pct": r["cobertura_pct"],
            "cambios": r["cambios"], "dab": r["dab"], "puntos": [[t["lat"], t["lon"], t["mhz"]] for t in r["tramos"]],
            "sin_calcular": r["sin_calcular"], "estimado_pct": r.get("estimado_pct", 0),
            "rds": {f"{c['mhz']:.1f}": c["rds"] for c in r["cambios"] if c.get("mhz") and c.get("rds")}}


def sitio(sid: str) -> dict | None:
    s = _por_id().get(sid)
    return _ficha(s) if s else None


def resumen() -> dict:
    d = datos()
    ss = d["sitios"]
    return {"version": d["version"], "fuentes": d["fuentes"], "sitios": len(ss),
            "espana": {"sitios": sum(1 for s in ss if s["pais"] == "ES"), "emisoras": sum(len(s.get("emisoras", [])) for s in ss),
                       "rne_sin_ubicacion": len(d.get("rne_sin_ubicacion", []))},
            "francia": {"sitios_fm": sum(1 for s in ss if s["pais"] == "FR" and tiene_fm(s)),
                        "frecuencias_fm": sum(len(s.get("emisoras", [])) for s in ss if s["pais"] == "FR"),
                        "sitios_dab": sum(1 for s in ss if s["pais"] == "FR" and tiene_dab(s))},
            "andorra": "sin datos abiertos oficiales", "coberturas_calculadas": len(coberturas()),
            "coberturas_por_calcular": sum(1 for s in ss if calculable(s) and s["id"] not in coberturas()), "en_cola": len(_cola)}


# ---------- API ----------
router = APIRouter()


def _bb(s: str):
    from .main import _bbox
    bb = _bbox(s)
    if bb[2] - bb[0] > 6 or bb[3] - bb[1] > 6:
        raise HTTPException(422, "Zona demasiado grande: acerca el mapa (máx. 6°)")
    return bb


@router.get("/api/radiodifusion/mapa")
async def mapa_api(request: Request, bbox: str, tipo: str = Query("fm", pattern="^(fm|dab|todos)$")):
    """Centros emisores de radio FM / DAB+ de la zona (bbox = sur,oeste,norte,este; máx. 6°) con su cobertura estimada ([[lat, lon], …]).
    España: frecuencias, red (FM local, RNE, Catalunya Ràdio) y potencia; Francia: radio, frecuencia, RDS, potencia y bloques DAB+ (Arcom); sitios solo de la ANFR sin frecuencias."""
    from .main import limit
    limit(request, "point")
    out = await asyncio.to_thread(mapa, _bb(bbox), tipo)
    out["en_cola"] = encolar(out.pop("_faltan")[:30])
    return out


@router.get("/api/radiodifusion/punto")
async def punto_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
                    mhz: float | None = Query(None, ge=87.5, le=108)):
    """Qué emisoras FM se oyen aquí según la cobertura estimada, los centros cercanos y (con mhz) quién emite en esa frecuencia."""
    from .main import limit
    limit(request, "point")
    out = await asyncio.to_thread(punto, lat, lon, mhz)
    encolar(out.pop("_faltan"))
    return out


@router.get("/api/radiodifusion/dab")
async def dab_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180)):
    """Bloques DAB+ de las redes estatales en este punto (FU-E y MF-I/MF-II por provincia o isla, con su frecuencia en MHz)."""
    from .main import limit
    limit(request, "point")
    return await asyncio.to_thread(dab, lat, lon)


@router.get("/api/radiodifusion/buscar")
async def buscar_api(request: Request, q: str = Query(min_length=2, max_length=60), lat: float | None = Query(None, ge=-90, le=90),
                     lon: float | None = Query(None, ge=-180, le=180), km: float = Query(150, ge=5, le=1500)):
    """Busca una radio por su nombre (RAC1, France Inter, Canal Sur…): sus frecuencias FM y bloques DAB+, de la más cercana a la
    más lejana si das lat/lon, y si llega a ese punto según la cobertura estimada."""
    from .main import limit
    limit(request, "point")
    return await asyncio.to_thread(buscar, q, lat, lon, km)


class SintonizarIn(BaseModel):
    coords: list[list[float]] | None = Field(None, max_length=5000)
    ruta_id: int | None = None
    radio: str | None = Field(None, max_length=60)
    paso_km: float = Field(5, ge=1, le=20)
    compacto: bool = False


@router.post("/api/radiodifusion/ruta")
async def ruta_api(request: Request, req: SintonizarIn):
    """Sintoniza por el camino: con `radio`, en qué frecuencia oírla en cada tramo de la ruta (coords o ruta_id) y dónde cambiar;
    sin `radio`, qué radios se oyen en más parte del recorrido."""
    from .main import limit
    from .radio_practica import RutaRadioIn, _coords
    limit(request, "point")
    c = _coords(request, RutaRadioIn(coords=req.coords, ruta_id=req.ruta_id))
    out = await asyncio.to_thread(sintonizar, c, (req.radio or "").strip() or None, req.paso_km)
    return compactar(out) if req.compacto else out


@router.get("/api/radiodifusion/memorias")
async def memorias_api(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
                       radios: str | None = Query(None, max_length=600), favoritas: bool = False, km: float = Query(80, ge=5, le=300),
                       formato: str = Query("json", pattern="^(json|chirp)$")):
    """Radios FM para programar en la emisora o el receptor (CSV de CHIRP, canales WFM de solo recepción): las radios indicadas
    (radios = nombres separados por comas), tus radios favoritas (favoritas=true, requiere sesión) o, sin nada, las que se oyen aquí."""
    from fastapi import Response

    from .main import limit
    limit(request, "point")
    lista = [x.strip() for x in (radios or "").split(",") if x.strip()] or None
    if favoritas:
        from .account import current
        from .radio_practica import de_persona
        favs = await asyncio.to_thread(de_persona, current(request)["sub"])
        lista = (lista or []) + [f["ref"] for f in favs if f["tipo"] == "radio"]
        if not lista:
            raise HTTPException(404, "Aún no tienes radios favoritas")
    out = await asyncio.to_thread(memorias_fm, lat, lon, lista, km)
    if formato == "chirp":
        return Response(content=chirp_fm_csv(out["frecuencias"]), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="radios-fm-chirp.csv"'})
    return out


@router.get("/api/radiodifusion/resumen")
async def resumen_api():
    """Qué datos hay: centros de España y Francia, fuentes y coberturas calculadas."""
    return await asyncio.to_thread(resumen)


@router.get("/api/radiodifusion/sitio/{sid}")
async def sitio_api(sid: str):
    """Ficha de un centro emisor (id de /api/radiodifusion/mapa) con su cobertura si está calculada."""
    out = await asyncio.to_thread(sitio, sid)
    if not out:
        raise HTTPException(404, "Centro emisor no encontrado")
    return out
