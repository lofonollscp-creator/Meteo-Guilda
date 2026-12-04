"""Diario de salidas: apuntas una salida (con lo que preveía la previsión a la hora de paso) y, al volver, se compara con lo que midieron
las estaciones cercanas (oficiales METAR/XEMA/AEMET y balizas APRS). Con varias salidas valoradas, saca tus límites reales
(«con rachas previstas de más de 50 km/h te das la vuelta»), que el asistente puede usar si se los pides.

Todo por reglas, sin IA. Se guarda en la cuenta: se borra con ella (DELETE /api/me) y sale en la descarga de datos.
Lo medido se guarda al hacer el repaso (las balizas APRS solo se conservan 7 días)."""
from __future__ import annotations

import asyncio
import json
import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import db, routing, rutas_guardadas
from .account import current

log = logging.getLogger("meteoguilda.diario")
router = APIRouter()
MAX_SALIDAS, MAX_PUNTOS = 300, 12
RADIO_KM, MARGEN_MIN = 20, 45


class Muestra(BaseModel):
    """Un punto del recorrido a su hora de paso, como las `muestras` de POST /api/route (meteo opcional: es lo previsto)."""
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    t: datetime | None = None
    d_km: float | None = None
    ele: float | None = None
    meteo: dict | None = None


class SalidaIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    inicio: datetime
    fin: datetime | None = None
    ruta_id: int | None = None
    modo: str = Field("foot", pattern="^(foot|car)$")
    muestras: list[Muestra] = Field(default_factory=list, max_length=40)
    valoracion: int | None = Field(None, ge=1, le=5)          # 1 mala … 5 perfecta
    vuelta: bool = False                                       # me di la vuelta / no la terminé
    notas: str | None = Field(None, max_length=600)


class SalidaPatch(BaseModel):
    nombre: str | None = Field(None, min_length=1, max_length=80)
    fin: datetime | None = None
    valoracion: int | None = Field(None, ge=1, le=5)
    vuelta: bool | None = None
    notas: str | None = Field(None, max_length=600)


def _utc(t: datetime | None) -> datetime | None:
    return None if t is None else (t if t.tzinfo else t.replace(tzinfo=timezone.utc))


def _reparte(xs: list, n: int) -> list:
    if len(xs) <= n:
        return xs
    return [xs[round(i * (len(xs) - 1) / (n - 1))] for i in range(n)]


PREV = ("temp_c", "viento_kmh", "racha_kmh", "lluvia_mm", "nieve_cm")


def _puntos(muestras: list[dict]) -> list[dict]:
    out = []
    for m in _reparte(muestras, MAX_PUNTOS):
        t = _utc(m["t"]) if isinstance(m.get("t"), datetime) else _utc(datetime.fromisoformat(m["t"])) if m.get("t") else None
        met = m.get("meteo") or {}
        out.append({"lat": round(m["lat"], 4), "lon": round(m["lon"], 4), "t": t.isoformat() if t else None, "d_km": m.get("d_km"), "ele": m.get("ele"),
                    "previsto": {k: met.get(k) for k in PREV if met.get(k) is not None} or None})
    return out


async def prever(http: httpx.AsyncClient, sub: str, b: SalidaIn) -> list[dict]:
    """Muestras con lo previsto calculadas ahora (solo si la salida está en las próximas 72 h o acaba de empezar)."""
    ini = _utc(b.inicio)
    if not (datetime.now(timezone.utc) - timedelta(hours=6) <= ini <= datetime.now(timezone.utc) + timedelta(hours=72)):
        return []
    wps, traza, modo = [(m.lat, m.lon) for m in b.muestras], None, b.modo
    if b.ruta_id is not None:
        r = await asyncio.to_thread(rutas_guardadas.una, sub, b.ruta_id)
        if not r:
            raise HTTPException(404, "No existe esa ruta guardada")
        wps, traza, modo = [(w["lat"], w["lon"]) for w in r["waypoints"]], r.get("traza"), ("car" if r["modo"] == "car" else "foot")
    if len(wps) < 2 and not traza:
        return []
    try:
        res = await routing.plan(http, waypoints=wps, gpx=None, mode=modo, depart=ini, coords=traza)
    except (ValueError, httpx.HTTPError, RuntimeError) as e:
        log.warning("diario: previsión: %s", e)
        return []
    return res.get("muestras") or []


def _vista(f: dict, completo: bool = False) -> dict:
    v = {"id": f["id"], "nombre": f["nombre"], "inicio": f["inicio"].isoformat(), "fin": f["fin"].isoformat() if f["fin"] else None,
         "ruta_id": f["ruta_id"], "valoracion": f["valoracion"], "vuelta": f["vuelta"], "notas": f["notas"],
         "con_prevision": any(p.get("previsto") for p in f["puntos"] or []), "repasada": f["repaso"] is not None,
         "veredicto": (f["repaso"] or {}).get("veredicto")}
    if completo:
        v |= {"puntos": f["puntos"], "repaso": f["repaso"]}
    return v


def una(sub: str, sid: int) -> dict | None:
    with db.pool().connection() as con:
        return con.execute("SELECT * FROM diario WHERE id = %s AND sub = %s", [sid, sub]).fetchone()


def lista(sub: str, n: int = 50) -> list[dict]:
    with db.pool().connection() as con:
        return [_vista(f) for f in con.execute("SELECT * FROM diario WHERE sub = %s ORDER BY inicio DESC LIMIT %s", [sub, n]).fetchall()]


def ultima(sub: str, nombre: str | None = None) -> dict | None:
    """La salida más reciente (o la que más se parece a `nombre`)."""
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM diario WHERE sub = %s ORDER BY inicio DESC LIMIT 100", [sub]).fetchall()
    q = (nombre or "").strip().lower()
    if q:
        return next((f for f in filas if q in f["nombre"].lower() or f["nombre"].lower() in q), None)
    return filas[0] if filas else None


# ---------- lo medido ----------
def _aprs(lat: float, lon: float, t: datetime) -> list[dict]:
    with db.pool().connection() as con:
        return con.execute(
            "SELECT DISTINCT ON (callsign) callsign, temp_c, wind_ms, gust_ms, rain_1h_mm FROM obs WHERE ts BETWEEN %s AND %s "
            "AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) ORDER BY callsign, abs(extract(epoch FROM ts - %s))",
            [t - timedelta(minutes=MARGEN_MIN), t + timedelta(minutes=MARGEN_MIN), lon, lat, RADIO_KM * 1000, t]).fetchall()


def _med(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


async def medido_punto(http: httpx.AsyncClient, p: dict) -> dict | None:
    """Lo que midieron las estaciones cerca del punto a su hora de paso (oficiales y APRS): mediana de temperatura y viento, racha máxima,
    lluvia de la última hora. None si no hay ninguna."""
    from . import verif
    t = datetime.fromisoformat(p["t"])
    try:
        est = await verif._oficiales(http, (p["lat"], p["lon"]), p.get("ele"), hacia=t)
    except Exception as e:  # noqa: BLE001
        log.warning("diario: oficiales: %s", e)
        est = []
    of = [o for o in est if o.get("hora") and (o.get("dist_km") or 0) <= RADIO_KM
          and abs((datetime.fromisoformat(o["hora"].replace("Z", "+00:00")) - t).total_seconds()) <= MARGEN_MIN * 60]
    try:
        ap = await asyncio.to_thread(_aprs, p["lat"], p["lon"], t)
    except Exception as e:  # noqa: BLE001
        log.warning("diario: APRS: %s", e)
        ap = []
    if not of and not ap:
        return None
    rachas = [o.get("racha_kmh") for o in of] + [a["gust_ms"] * 3.6 for a in ap if a.get("gust_ms") is not None]
    rachas = [x for x in rachas if x is not None]
    return {"temp_c": _med([o.get("temp_c") for o in of] or [a["temp_c"] for a in ap]),
            "viento_kmh": _med([o.get("viento_kmh") for o in of] + [a["wind_ms"] * 3.6 for a in ap if a.get("wind_ms") is not None]),
            "racha_kmh": round(max(rachas)) if rachas else None,
            "lluvia_mm": _med([o.get("lluvia_1h_mm") for o in of] + [a.get("rain_1h_mm") for a in ap]),
            "estaciones": len(of) + len(ap), "oficiales": len(of)}


def comparar(puntos: list[dict]) -> dict:
    """Resumen previsto frente a medido y un veredicto en una frase."""
    pares = [(p["previsto"], p["medido"]) for p in puntos if p.get("previsto") and p.get("medido")]
    if not pares:
        return {"comparados": 0, "veredicto": "No hay estaciones con datos cerca del recorrido a esas horas: no se puede comparar."}

    def media(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.fmean(xs), 1) if xs else None
    dt = media([m.get("temp_c") - pv["temp_c"] for pv, m in pares if m.get("temp_c") is not None and pv.get("temp_c") is not None])
    rp = max((pv.get("racha_kmh") or 0 for pv, _ in pares), default=0)
    rm = max((m.get("racha_kmh") or 0 for _, m in pares), default=0)
    lp = round(sum(pv.get("lluvia_mm") or 0 for pv, _ in pares), 1)
    lm = round(sum(m.get("lluvia_mm") or 0 for _, m in pares), 1)
    frases = []
    if dt is not None and abs(dt) >= 2:
        frases.append(f"hizo {abs(dt):g}° {'más calor' if dt > 0 else 'más frío'} de lo previsto")
    if rm and rp and abs(rm - rp) >= 15:
        frases.append(f"las rachas fueron {'más fuertes' if rm > rp else 'más flojas'} ({rm:g} km/h medidos frente a {rp:g} previstos)")
    if (lp < 0.5) != (lm < 0.5):
        frases.append("llovió y no se esperaba" if lm >= 0.5 else "se esperaba lluvia y no llovió")
    veredicto = ("La previsión acertó: " + "temperatura, viento y lluvia dentro de lo esperado.") if not frases else ("Diferencias: " + "; ".join(frases) + ".")
    return {"comparados": len(pares), "dif_temp_c": dt, "racha_prevista_kmh": rp, "racha_medida_kmh": rm, "lluvia_prevista_mm": lp, "lluvia_medida_mm": lm,
            "veredicto": veredicto, "nota": "Estaciones a ≤ 20 km y ±45 min de cada hora de paso; pueden estar más bajas o resguardadas que el recorrido."}


async def repasar(http: httpx.AsyncClient, sub: str, sid: int) -> dict:
    f = await asyncio.to_thread(una, sub, sid)
    if not f:
        raise HTTPException(404, "No existe esa salida")
    ahora = datetime.now(timezone.utc)
    puntos = f["puntos"] or []
    pend = [p for p in puntos if p.get("t") and datetime.fromisoformat(p["t"]) <= ahora and not p.get("medido")]
    if not any(p.get("t") for p in puntos):
        raise HTTPException(422, "Esta salida no tiene horas de paso: no se puede comparar")
    if puntos and all(datetime.fromisoformat(p["t"]) > ahora for p in puntos if p.get("t")):
        raise HTTPException(409, "La salida aún no ha empezado: haz el repaso a la vuelta")
    res = await asyncio.gather(*(medido_punto(http, p) for p in pend))
    for p, m in zip(pend, res):
        if m:
            p["medido"] = m
    rep = {**comparar(puntos), "hecho": ahora.isoformat()}
    with db.pool().connection() as con:
        con.execute("UPDATE diario SET puntos = %s, repaso = %s WHERE id = %s AND sub = %s", [json.dumps(puntos), json.dumps(rep), sid, sub])
    return {**_vista({**f, "puntos": puntos, "repaso": rep}, True)}


# ---------- tus límites ----------
def limites(sub: str) -> dict:
    """Lo que dicen tus salidas valoradas: con qué tiempo previsto disfrutaste (4-5) y con cuál te diste la vuelta o lo pasaste mal (1-2)."""
    with db.pool().connection() as con:
        filas = con.execute("SELECT puntos, valoracion, vuelta FROM diario WHERE sub = %s AND (valoracion IS NOT NULL OR vuelta)", [sub]).fetchall()

    def peor(f: dict) -> dict:
        pv = [p.get("previsto") or {} for p in f["puntos"] or []]
        return {"racha": max((x.get("racha_kmh") or 0 for x in pv), default=None) if pv else None,
                "frio": min((x["temp_c"] for x in pv if x.get("temp_c") is not None), default=None),
                "lluvia": round(sum(x.get("lluvia_mm") or 0 for x in pv), 1) if pv else None}
    buenas = [peor(f) for f in filas if (f["valoracion"] or 0) >= 4 and not f["vuelta"]]
    malas = [peor(f) for f in filas if f["vuelta"] or (f["valoracion"] or 5) <= 2]
    out: dict[str, Any] = {"salidas_valoradas": len(filas), "buenas": len(buenas), "malas": len(malas)}
    frases = []
    rb = [x["racha"] for x in buenas if x["racha"]]
    rm = [x["racha"] for x in malas if x["racha"]]
    if rb:
        out["racha_comoda_hasta_kmh"] = max(rb)
        frases.append(f"Disfrutaste con rachas previstas de hasta {max(rb):g} km/h")
    if rm:
        out["racha_problema_desde_kmh"] = min(rm)
        frases.append(f"Te diste la vuelta o lo pasaste mal con rachas previstas desde {min(rm):g} km/h")
    fb = [x["frio"] for x in buenas if x["frio"] is not None]
    if fb:
        out["frio_comodo_hasta_c"] = min(fb)
        frases.append(f"Saliste a gusto con mínimas de hasta {min(fb):g}°")
    lm = [x["lluvia"] for x in malas if x["lluvia"]]
    if lm:
        out["lluvia_problema_desde_mm"] = min(lm)
    out["resumen"] = frases or ["Aún no hay bastantes salidas valoradas: valora 3 o 4 (y marca si te diste la vuelta) para ver tus límites."]
    out["nota"] = "Sale de la previsión que había para cada salida, no de lo medido; orientativo."
    return out


# ---------- API ----------
@router.get("/api/diario")
def ver_lista(request: Request):
    """Tu diario de salidas (las más recientes primero)."""
    return {"salidas": lista(current(request)["sub"]), "maximo": MAX_SALIDAS}


@router.post("/api/diario", status_code=201)
async def apuntar(request: Request, b: SalidaIn):
    """Apunta una salida. Con `muestras` (las de POST /api/route, con su `meteo`) se guarda esa previsión; sin ellas, y si la salida es en
    las próximas 72 h, se calcula ahora con `ruta_id` o con los puntos que mandes."""
    sub = current(request)["sub"]
    muestras = [m.model_dump() for m in b.muestras]
    if not any(m.get("meteo") for m in muestras):
        calc = await prever(request.app.state.http, sub, b)
        muestras = calc or muestras
    puntos = _puntos(muestras)
    with db.pool().connection() as con:
        if con.execute("SELECT count(*) AS n FROM diario WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_SALIDAS:
            raise HTTPException(409, f"Máximo {MAX_SALIDAS} salidas en el diario; borra alguna antes")
        f = con.execute("INSERT INTO diario (sub, nombre, inicio, fin, ruta_id, puntos, valoracion, vuelta, notas) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                        [sub, b.nombre.strip(), _utc(b.inicio), _utc(b.fin), b.ruta_id, json.dumps(puntos), b.valoracion, b.vuelta,
                         (b.notas or "").strip() or None]).fetchone()
    return _vista(f, True)


@router.get("/api/diario/limites")
def ver_limites(request: Request):
    """Tus límites según las salidas valoradas (rachas, frío y lluvia previstos con los que disfrutaste o te diste la vuelta)."""
    return limites(current(request)["sub"])


@router.get("/api/diario/{sid}")
def ver(request: Request, sid: int):
    f = una(current(request)["sub"], sid)
    if not f:
        raise HTTPException(404, "No existe esa salida")
    return _vista(f, True)


@router.patch("/api/diario/{sid}")
def cambiar(request: Request, sid: int, b: SalidaPatch):
    """Cambia nombre, fin, valoración (1-5), si te diste la vuelta o las notas."""
    sub = current(request)["sub"]
    campos = {k: v for k, v in b.model_dump(exclude_unset=True).items()}
    if not campos:
        raise HTTPException(422, "Nada que cambiar")
    if "fin" in campos:
        campos["fin"] = _utc(campos["fin"])
    sets = ", ".join(f"{k} = %s" for k in campos)
    with db.pool().connection() as con:
        f = con.execute(f"UPDATE diario SET {sets} WHERE id = %s AND sub = %s RETURNING *", [*campos.values(), sid, sub]).fetchone()   # noqa: S608 (claves del modelo)
    if not f:
        raise HTTPException(404, "No existe esa salida")
    return _vista(f, True)


@router.post("/api/diario/{sid}/repaso")
async def repaso(request: Request, sid: int):
    """Compara lo previsto con lo que midieron las estaciones cercanas a cada hora de paso y lo guarda (veredicto en una frase)."""
    from .main import limit
    limit(request, "route")
    return await repasar(request.app.state.http, current(request)["sub"], sid)


@router.delete("/api/diario/{sid}")
def borrar(request: Request, sid: int):
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM diario WHERE id = %s AND sub = %s", [sid, current(request)["sub"]]).rowcount:
            raise HTTPException(404, "No existe esa salida")
    return {"ok": True}


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM diario WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        return [_vista(f, True) for f in con.execute("SELECT * FROM diario WHERE sub = %s ORDER BY inicio", [sub]).fetchall()]
