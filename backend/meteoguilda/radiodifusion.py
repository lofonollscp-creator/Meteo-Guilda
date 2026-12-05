"""Radio FM y DAB+: centros emisores de España y Francia, cobertura estimada y bloques DAB+ (dic-2026).

Datos (data/radiodifusion.json, preparado a partir de fuentes oficiales abiertas):
- España, FM local: MTDFP «Emisoras FM de ámbito local» (19 CCAA): frecuencia, p.r.a., polarización, cota, altura y HEFM.
- España, Catalunya Ràdio: centros emisores de la CCMA (transparència Generalitat) con sus 4 programas.
- España, RNE: MTDFP «Emisoras FM de RNE»: frecuencia y potencia, SIN coordenadas; se sitúan en el municipio («ubic: municipio»)
  o en el centro conocido de mismo nombre; las que no se pudieron situar van aparte (rne_sin_ubicacion).
- Francia: ANFR «installations radioélectriques de plus de 5 watts»: sitios con emisores FM y DAB+ (coordenadas, altura, operador).
  La ANFR publica la banda, no la frecuencia ni la emisora: de Francia se sabe dónde hay emisores y cuántos, no qué emiten.
- Andorra: no hay datos abiertos oficiales de sus emisores; se dice así en vez de inventarlo.
- DAB+ en España: plan del MTDFP (redes estatales): FU-E bloque 11B (11D en Canarias) y MF-I/MF-II por provincia o isla.

Cobertura: línea de vista sobre el relieve (DEM, 24 rumbos, curvatura 4/3, receptor a 1,5 m) hasta un alcance según la potencia
(≈ 25·p.r.a.^¼ km, entre 15 y 100); se calcula en segundo plano, pocas por hora, y se guarda (tabla radiodifusion_cobertura).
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

from . import openmeteo, radio
from .db import pool

log = logging.getLogger("meteoguilda.radiodifusion")
POR_CICLO = 20
PAUSA_S = 15
MAX_COLA = 200
_cola: deque[str] = deque()
_cob: dict[str, dict] | None = None          # sitio → {"anillo": [[lat, lon], …], "radio_km": x}

ANDORRA = (42.42, 1.40, 42.66, 1.79)
RED = {"local": "FM local", "rne": "RNE", "ccma": "Catalunya Ràdio (CCMA)"}
BLOQUE_MHZ = {"8A": 195.936, "8B": 197.648, "8C": 199.360, "8D": 201.072, "9A": 202.928, "9B": 204.640, "9C": 206.352, "9D": 208.064,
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


def alcance_km(s: dict) -> float:
    """Alcance máximo a probar (km): por la mayor p.r.a. conocida; sin potencia, por el tipo de sitio."""
    erp = max((e.get("erp_kw") or 0 for e in s.get("emisoras", [])), default=0)
    if erp:
        return round(min(max(25 * erp ** 0.25, 15), 100), 1)
    if s.get("pais") == "FR":
        return 60.0 if (s.get("operador") in ("TDF", "TOWERCAST") or (s.get("n_fm") or 0) >= 3) else 30.0
    return 50.0 if any(e.get("red") == "ccma" for e in s.get("emisoras", [])) else 30.0


def tiene_dab(s: dict) -> bool:
    return (s.get("n_dab") or 0) > 0


def tiene_fm(s: dict) -> bool:
    return bool(s.get("emisoras")) or (s.get("n_fm") or 0) > 0


def calculable(s: dict) -> bool:
    return s.get("ubic") != "municipio"


def _ficha(s: dict, cob: bool = True, desde: tuple[float, float] | None = None) -> dict:
    out = {"id": s["id"], "pais": s["pais"], "nombre": s.get("nombre"), "provincia": s.get("prov"), "lat": s["lat"], "lon": s["lon"],
           "ubicacion": s.get("ubic"), "cota_m": s.get("cota_m"), "altura_m": s.get("ant_m"), "hefm_m": s.get("hefm_m"),
           "operador": s.get("operador"), "alcance_km": alcance_km(s),
           "emisoras": [{"mhz": e["mhz"], "red": RED.get(e.get("red"), e.get("red")), "nombre": e.get("nombre"), "erp_kw": e.get("erp_kw"),
                         "pol": e.get("pol")} for e in s.get("emisoras", [])],
           "n_fm": s.get("n_fm") if s["pais"] == "FR" else len(s.get("emisoras", [])), "n_dab": s.get("n_dab") or 0}
    if desde:
        out["dist_km"] = round(km(desde[0], desde[1], s["lat"], s["lon"]), 1)
    if cob:
        c = coberturas().get(s["id"])
        out["cobertura"] = c["anillo"] if c else None
    return out


# ---------- coberturas guardadas ----------
def coberturas() -> dict[str, dict]:
    global _cob
    if _cob is None:
        try:
            with pool().connection() as con:
                _cob = {r["sitio"]: {"anillo": r["anillo"], "radio_km": r["radio_km"]}
                        for r in con.execute("SELECT sitio, anillo, radio_km FROM radiodifusion_cobertura").fetchall()}
        except Exception as e:  # noqa: BLE001
            log.info("coberturas FM: %s", e)
            return {}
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
    rng = alcance_km(s)
    step = 2.0 if rng <= 30 else 4.0
    dists = [step * (j + 1) for j in range(int(rng / step))]
    pts = [(s["lat"], s["lon"])] + [radio.destination(s["lat"], s["lon"], 360 * a / azimuths, d) for a in range(azimuths) for d in dists]
    elev = await openmeteo.elevations(pts, http)
    tx, rest = elev[0], elev[1:]
    h = float(s.get("ant_m") or 30)
    lim = [radio.radial_limit(tx, h, dists, rest[a * len(dists):(a + 1) * len(dists)], max_gap=1) for a in range(azimuths)]
    anillo = [[round(la, 4), round(lo, 4)] for la, lo in radio.coverage_ring(s["lat"], s["lon"], lim)]
    media = round(sum(lim) / len(lim), 1)
    with pool().connection() as con:
        con.execute("INSERT INTO radiodifusion_cobertura (sitio, anillo, radio_km) VALUES (%s, %s, %s) "
                    "ON CONFLICT (sitio) DO UPDATE SET anillo = EXCLUDED.anillo, radio_km = EXCLUDED.radio_km, calculada_at = now()",
                    [sid, json.dumps(anillo), media])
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
            "sin_calcular": len(faltan), "nota": NOTA_COB + (" Francia: la ANFR publica dónde hay emisores, no qué frecuencia ni qué emisora."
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
                                      "centro": s.get("nombre"), "sitio": s["id"]})
    out = {"llegan": [_ficha(s, False, (lat, lon)) for s in llegan][:20], "frecuencias": sorted(oir.values(), key=lambda x: x["mhz"]),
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
        dabs = [{**_ficha(s, False, (lat, lon))} for d, s in cerca if tiene_dab(s)][:10]
        return {"pais": "FR", "bloques": [], "centros_dab": dabs,
                "nota": "Francia: centros con DAB+ según la ANFR (no publica los múltiplex por centro). La mayoría de radios "
                        "nacionales ya emiten en DAB+ en las grandes ciudades."}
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


def sitio(sid: str) -> dict | None:
    s = _por_id().get(sid)
    return _ficha(s) if s else None


def resumen() -> dict:
    d = datos()
    ss = d["sitios"]
    return {"version": d["version"], "fuentes": d["fuentes"], "sitios": len(ss),
            "espana": {"sitios": sum(1 for s in ss if s["pais"] == "ES"), "emisoras": sum(len(s.get("emisoras", [])) for s in ss),
                       "rne_sin_ubicacion": len(d.get("rne_sin_ubicacion", []))},
            "francia": {"sitios_fm": sum(1 for s in ss if s["pais"] == "FR" and (s.get("n_fm") or 0)),
                        "sitios_dab": sum(1 for s in ss if s["pais"] == "FR" and tiene_dab(s))},
            "andorra": "sin datos abiertos oficiales", "coberturas_calculadas": len(coberturas())}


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
    España: frecuencias, red (FM local, RNE, Catalunya Ràdio) y potencia; Francia: sitios con cuántos emisores FM y DAB+ (ANFR)."""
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
