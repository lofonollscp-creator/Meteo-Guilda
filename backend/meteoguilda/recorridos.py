"""Recorridos grabados (modo «Strava» de la app): lo que la persona ha andado, corrido o pedaleado, con su traza GPS real.

Calcula por reglas la distancia, el tiempo total y en movimiento, el ritmo, el desnivel y los parciales por kilómetro, y guarda lo
que midieron las estaciones cercanas al empezar, a mitad y al acabar (las mismas que usa el repaso del diario). Se puede exportar a
GPX, convertir en una ruta guardada para planificar la próxima vez con la previsión, o subir desde un fichero de otra app
(GPX/KML/TCX/GeoJSON con horas, ver formatos_ruta.py).

Es de la cuenta: se borra con ella (DELETE /api/me) y sale en la descarga de datos."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal
from xml.sax.saxutils import escape

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import db, formatos_ruta, routing, rutas_guardadas
from .account import current
from .qc import haversine_km

log = logging.getLogger("meteoguilda.recorridos")
router = APIRouter()
MAX_RECORRIDOS = 500
MAX_TRAZA = 3000
PARADO_KMH = 1.0          # por debajo, en pausa (fotos, comer, mirar el mapa)
HUECO_S = 300             # más de 5 min sin puntos: no cuenta como movimiento
DESNIVEL_M = 4.0          # ruido de altitud del GPS que no se suma
DEPORTES = {"pie": "A pie", "carrera": "Carrera", "bici": "Bici"}


class PuntoRec(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    ele: float | None = Field(None, ge=-500, le=9000)
    t: datetime | None = None
    pausa: bool | None = None   # primer punto tras una pausa: el salto desde el anterior no cuenta


class RecorridoIn(BaseModel):
    nombre: str | None = Field(None, max_length=80)
    deporte: Literal["pie", "carrera", "bici"] = "pie"
    puntos: list[PuntoRec] = Field(default_factory=list, max_length=formatos_ruta.MAX_PUNTOS)
    texto: str | None = Field(None, max_length=6_000_000)   # o el fichero de otra app (GPX/KML/TCX/GeoJSON)
    notas: str | None = Field(None, max_length=600)


class RecorridoPatch(BaseModel):
    nombre: str | None = Field(None, min_length=1, max_length=80)
    notas: str | None = Field(None, max_length=600)
    deporte: Literal["pie", "carrera", "bici"] | None = None


class ComoRutaIn(BaseModel):
    nombre: str | None = Field(None, max_length=80)


def _utc(t: datetime | None) -> datetime | None:
    return None if t is None else (t if t.tzinfo else t.replace(tzinfo=timezone.utc))


def _ritmo(seg: float, km: float) -> str | None:
    """«12:30» min/km."""
    if km < 0.05 or seg <= 0:
        return None
    s = round(seg / km)
    return f"{s // 60}:{s % 60:02d}"


def estadisticas(pts: list[dict]) -> dict:
    """Distancia, tiempos, ritmo, desnivel, altitudes y parciales por km. Los puntos traen lat, lon y, si hay, ele y t (datetime).
    Un punto con «pausa» empieza un tramo nuevo (tras pausar la grabación): el salto desde el anterior no suma distancia ni tiempo en movimiento."""
    cum = [0.0]
    for a, b in zip(pts, pts[1:]):
        cum.append(cum[-1] + (0.0 if b.get("pausa") else haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])))
    km = cum[-1]
    con_t = all(p.get("t") for p in pts)
    total = movimiento = 0.0
    vmax = 0.0
    if con_t:
        total = (pts[-1]["t"] - pts[0]["t"]).total_seconds()
        for i in range(1, len(pts)):
            dt = (pts[i]["t"] - pts[i - 1]["t"]).total_seconds()
            dd = cum[i] - cum[i - 1]
            if not pts[i].get("pausa") and 0 < dt <= HUECO_S and dd / (dt / 3600) >= PARADO_KMH:
                movimiento += dt
                if dt >= 5:
                    vmax = max(vmax, dd / (dt / 3600))
    eles = [(cum[i], p["ele"]) for i, p in enumerate(pts) if p.get("ele") is not None]
    sube = baja = 0
    if len(eles) >= 2:
        sube, baja = routing.profile_stats([d for d, _ in eles], [e for _, e in eles], DESNIVEL_M)
    parciales = []
    if con_t and km >= 1:
        # ritmo de cada km con el tiempo EN MOVIMIENTO (las paradas no lo empeoran), como Strava
        mov_ini, mov, ini_e, k = 0.0, 0.0, pts[0].get("ele"), 1
        for i in range(1, len(pts)):
            dt = (pts[i]["t"] - pts[i - 1]["t"]).total_seconds()
            dd = cum[i] - cum[i - 1]
            seg_mov = dt if not pts[i].get("pausa") and 0 < dt <= HUECO_S and dd / (dt / 3600) >= PARADO_KMH else 0.0
            while k <= km and cum[i] >= k:
                f = (k - cum[i - 1]) / max(1e-9, dd)
                hasta = mov + seg_mov * f
                e = pts[i].get("ele")
                parciales.append({"km": k, "ritmo": _ritmo(hasta - mov_ini, 1.0),
                                  "desnivel_m": round(e - ini_e) if e is not None and ini_e is not None else None})
                mov_ini, ini_e, k = hasta, e, k + 1
            mov += seg_mov
    return {
        "distancia_km": round(km, 2),
        "tiempo_total_s": round(total) if con_t else None,
        "tiempo_movimiento_s": round(movimiento) if con_t else None,
        "ritmo_min_km": _ritmo(movimiento, km) if con_t else None,
        "velocidad_kmh": round(km / (movimiento / 3600), 1) if con_t and movimiento > 0 else None,
        "velocidad_max_kmh": round(vmax, 1) if vmax else None,
        "desnivel_positivo_m": sube, "desnivel_negativo_m": baja,
        "altitud_max_m": round(max(e for _, e in eles)) if eles else None,
        "altitud_min_m": round(min(e for _, e in eles)) if eles else None,
        "parciales": parciales[:200],
    }


async def tiempo_que_hizo(http, pts: list[dict]) -> dict | None:
    """Lo que midieron las estaciones (oficiales y APRS) cerca del inicio, la mitad y el final, a esas horas."""
    from . import diario
    if not pts or not pts[0].get("t"):
        return None
    tramos = {"inicio": pts[0], "mitad": pts[len(pts) // 2], "final": pts[-1]}

    async def uno(p):
        try:
            return await asyncio.wait_for(diario.medido_punto(http, {"lat": p["lat"], "lon": p["lon"], "ele": p.get("ele"), "t": p["t"].isoformat()}), 25)
        except Exception as e:  # noqa: BLE001
            log.warning("recorridos: estaciones: %s", e)
            return None
    res = dict(zip(tramos, await asyncio.gather(*(uno(p) for p in tramos.values()))))
    if not any(res.values()):
        return None
    temps = [m["temp_c"] for m in res.values() if m and m.get("temp_c") is not None]
    rachas = [m["racha_kmh"] for m in res.values() if m and m.get("racha_kmh") is not None]
    lluvia = sum(m.get("lluvia_mm") or 0 for m in res.values() if m)
    partes = []
    if temps:
        partes.append(f"{round(min(temps))}–{round(max(temps))} °C" if round(min(temps)) != round(max(temps)) else f"{round(temps[0])} °C")
    if rachas:
        partes.append(f"rachas de hasta {max(rachas)} km/h")
    partes.append("con lluvia" if lluvia >= 0.5 else "sin lluvia")
    return {**res, "resumen": ", ".join(partes).capitalize() + ".",
            "nota": "Estaciones a ≤ 20 km y ±45 min; pueden estar más bajas o resguardadas que el recorrido."}


def _desde_texto(texto: str) -> tuple[list[dict], str | None]:
    leido = formatos_ruta.leer(texto)
    pts = []
    for p in leido["puntos"]:
        q = {"lat": p["lat"], "lon": p["lon"], "ele": p.get("ele")}
        if p.get("t"):
            q["t"] = _utc(datetime.fromisoformat(p["t"]))
        pts.append(q)
    return pts, leido["nombre"]


def _nombre_por_defecto(deporte: str, ini: datetime | None) -> str:
    if not ini:
        return f"{DEPORTES[deporte]} sin fecha"
    h = ini.astimezone(timezone(timedelta(hours=1))).hour
    franja = "matinal" if h < 12 else "de tarde" if h < 20 else "nocturna"
    return {"pie": f"Caminata {franja}", "carrera": f"Carrera {franja}", "bici": f"Ruta en bici {franja}"}[deporte]


def _compacta(pts: list[dict]) -> list[list]:
    """[[lat, lon, ele|null, segundos desde el inicio|null]] con ≤ MAX_TRAZA puntos; tras una pausa el punto lleva un 5.º elemento 1."""
    t0 = pts[0].get("t")
    pausas = {i for i, p in enumerate(pts) if p.get("pausa")}
    if len(pts) > MAX_TRAZA:
        # al aclarar la traza se conservan los puntos de reanudación
        idx = sorted({int(i * len(pts) / MAX_TRAZA) for i in range(MAX_TRAZA)} | pausas | {len(pts) - 1})
    else:
        idx = range(len(pts))
    out = []
    for i in idx:
        p = pts[i]
        fila = [round(p["lat"], 5), round(p["lon"], 5), round(p["ele"], 1) if p.get("ele") is not None else None,
                round((p["t"] - t0).total_seconds()) if t0 and p.get("t") else None]
        out.append(fila + [1] if i in pausas else fila)
    return out


def _vista(f: dict, completo: bool = False) -> dict:
    out = {k: f[k] for k in ("id", "nombre", "deporte", "notas", "ruta_id") if k in f}
    out["deporte_texto"] = DEPORTES.get(f["deporte"], f["deporte"])
    out["inicio"] = f["inicio"].isoformat() if f.get("inicio") else None
    out["fin"] = f["fin"].isoformat() if f.get("fin") else None
    est = dict(f.get("stats") or {})
    if not completo:
        est.pop("parciales", None)
    out.update(est)
    if completo:
        out["traza"] = f.get("traza") or []
        out["tiempo"] = f.get("tiempo")
    elif f.get("tiempo"):
        out["tiempo_resumen"] = (f["tiempo"] or {}).get("resumen")
    return out


def una(sub: str, rid: int) -> dict | None:
    with db.pool().connection() as con:
        return con.execute("SELECT * FROM recorridos WHERE id = %s AND sub = %s", [rid, sub]).fetchone()


def ultimo(sub: str, nombre: str | None = None) -> dict | None:
    """El último recorrido, o el último cuyo nombre contiene el texto: lo usa el asistente («mi caminata de ayer»)."""
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM recorridos WHERE sub = %s ORDER BY inicio DESC NULLS LAST, id DESC LIMIT 100", [sub]).fetchall()
    q = (nombre or "").strip().lower()
    return next((f for f in filas if not q or q in f["nombre"].lower()), None)


def lista(sub: str, n: int = 100) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute("SELECT id, nombre, deporte, notas, ruta_id, inicio, fin, stats, tiempo FROM recorridos WHERE sub = %s "
                            "ORDER BY inicio DESC NULLS LAST, id DESC LIMIT %s", [sub, n]).fetchall()
    return [_vista(f) for f in filas]


def totales(sub: str, ahora: datetime | None = None) -> dict:
    """Últimos 7 días, últimos 30 días y año en curso: número, km, desnivel y horas en movimiento."""
    ahora = ahora or datetime.now(timezone.utc)
    with db.pool().connection() as con:
        filas = con.execute("SELECT inicio, deporte, stats FROM recorridos WHERE sub = %s AND inicio >= %s",
                            [sub, min(ahora - timedelta(days=30), ahora.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0))]).fetchall()

    def suma(desde: datetime) -> dict:
        fs = [f for f in filas if f["inicio"] and f["inicio"] >= desde]
        return {"recorridos": len(fs), "km": round(sum((f["stats"] or {}).get("distancia_km") or 0 for f in fs), 1),
                "desnivel_m": round(sum((f["stats"] or {}).get("desnivel_positivo_m") or 0 for f in fs)),
                "horas": round(sum((f["stats"] or {}).get("tiempo_movimiento_s") or 0 for f in fs) / 3600, 1)}
    return {"semana": suma(ahora - timedelta(days=7)), "mes": suma(ahora - timedelta(days=30)),
            "año": suma(ahora.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0))}


def gpx(f: dict) -> str:
    t0 = f.get("inicio")
    filas = []
    for fila in f.get("traza") or []:
        lat, lon, ele, s = fila[:4]
        if len(fila) > 4 and fila[4] and filas:
            filas.append("</trkseg><trkseg>")   # tramo nuevo tras una pausa
        hijos = (f"<ele>{ele}</ele>" if ele is not None else "") + (
            f"<time>{(t0 + timedelta(seconds=s)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}</time>" if t0 and s is not None else "")
        filas.append(f'<trkpt lat="{lat}" lon="{lon}">{hijos}</trkpt>')
    tipo = {"pie": "hiking", "carrera": "running", "bici": "cycling"}.get(f["deporte"], "hiking")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<gpx version="1.1" creator="Meteo Guilda" xmlns="http://www.topografix.com/GPX/1/1">'
            f"<trk><name>{escape(f['nombre'])}</name><type>{tipo}</type><trkseg>{''.join(filas)}</trkseg></trk></gpx>\n")


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM recorridos WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM recorridos WHERE sub = %s ORDER BY id", [sub]).fetchall()
    return [_vista(f, completo=True) for f in filas]


@router.get("/api/recorridos")
def ver_lista(request: Request):
    """Tus recorridos grabados (sin la traza) y los totales de 7 días, 30 días y el año."""
    sub = current(request)["sub"]
    return {"recorridos": lista(sub), "totales": totales(sub), "maximo": MAX_RECORRIDOS}


@router.post("/api/recorridos", status_code=201)
async def subir(request: Request, b: RecorridoIn):
    """Guarda un recorrido grabado: `puntos` [{lat, lon, ele?, t?}] (la app) o `texto` con el fichero de otra app.
    Devuelve las estadísticas y lo que midieron las estaciones cercanas."""
    sub = current(request)["sub"]
    nombre_fichero = None
    if b.texto:
        try:
            pts, nombre_fichero = _desde_texto(b.texto)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    else:
        pts = [{"lat": p.lat, "lon": p.lon, "ele": p.ele, "t": _utc(p.t), **({"pausa": True} if p.pausa else {})} for p in b.puntos]
    if len(pts) < 2:
        raise HTTPException(422, "El recorrido necesita al menos dos puntos")
    if any(p.get("t") for p in pts) and not all(p.get("t") for p in pts):
        for p in pts:
            p["t"] = None
    if pts[0].get("t"):
        pts.sort(key=lambda p: p["t"])
    est = estadisticas(pts)
    if est["distancia_km"] < 0.02:
        raise HTTPException(422, "El recorrido es demasiado corto")
    with db.pool().connection() as con:
        if con.execute("SELECT count(*) AS n FROM recorridos WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_RECORRIDOS:
            raise HTTPException(409, f"Máximo {MAX_RECORRIDOS} recorridos; borra alguno antes")
    tiempo = await tiempo_que_hizo(request.app.state.http, pts) if pts[0].get("t") and (datetime.now(timezone.utc) - pts[0]["t"]) < timedelta(days=6) else None
    nombre = ((b.nombre or "").strip() or nombre_fichero or _nombre_por_defecto(b.deporte, pts[0].get("t")))[:80]
    with db.pool().connection() as con:
        rid = con.execute("INSERT INTO recorridos (sub, nombre, deporte, inicio, fin, traza, stats, tiempo, notas) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                          [sub, nombre, b.deporte, pts[0].get("t"), pts[-1].get("t"), json.dumps(_compacta(pts)), json.dumps(est),
                           json.dumps(tiempo) if tiempo else None, (b.notas or "").strip() or None]).fetchone()["id"]
    return _vista(una(sub, rid), completo=False) | {"parciales": est["parciales"], "tiempo": tiempo}


@router.get("/api/recorridos/{rid}")
def ver(request: Request, rid: int):
    """Un recorrido con su traza [[lat, lon, ele, segundos]], los parciales por km y el tiempo que hizo."""
    f = una(current(request)["sub"], rid)
    if not f:
        raise HTTPException(404, "No existe ese recorrido")
    return _vista(f, completo=True)


@router.get("/api/recorridos/{rid}/gpx")
def ver_gpx(request: Request, rid: int):
    """El recorrido en GPX (con altitud y hora) para Strava, Wikiloc, Komoot o un GPS."""
    f = una(current(request)["sub"], rid)
    if not f:
        raise HTTPException(404, "No existe ese recorrido")
    nombre = "".join(c if c.isalnum() or c in " -_" else "_" for c in f["nombre"]).strip() or "recorrido"
    return Response(gpx(f), media_type="application/gpx+xml", headers={"Content-Disposition": f'attachment; filename="{nombre}.gpx"'})


@router.patch("/api/recorridos/{rid}")
def cambiar(request: Request, rid: int, b: RecorridoPatch):
    sub = current(request)["sub"]
    cambios = {k: v for k, v in b.model_dump().items() if v is not None}
    if not una(sub, rid):
        raise HTTPException(404, "No existe ese recorrido")
    if cambios:
        sets = ", ".join(f"{k} = %s" for k in cambios)
        with db.pool().connection() as con:
            con.execute(f"UPDATE recorridos SET {sets} WHERE id = %s AND sub = %s", [*cambios.values(), rid, sub])  # noqa: S608
    return _vista(una(sub, rid))


@router.post("/api/recorridos/{rid}/ruta", status_code=201)
def como_ruta(request: Request, rid: int, b: ComoRutaIn | None = None):
    """Convierte el recorrido en una RUTA GUARDADA (con su traza real) para planificar la próxima vez con la previsión y las alertas."""
    sub = current(request)["sub"]
    f = una(sub, rid)
    if not f:
        raise HTTPException(404, "No existe ese recorrido")
    coords = [(p[0], p[1]) for p in f["traza"] or []]
    if len(coords) < 2:
        raise HTTPException(422, "El recorrido necesita al menos dos puntos")
    nombre = ((b.nombre if b else None) or f["nombre"]).strip()[:80]
    r = rutas_guardadas.guardar_traza(sub, nombre, "foot", coords)
    with db.pool().connection() as con:
        con.execute("UPDATE recorridos SET ruta_id = %s WHERE id = %s", [r["id"], rid])
    return r


@router.delete("/api/recorridos/{rid}")
def borrar(request: Request, rid: int):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        n = con.execute("DELETE FROM recorridos WHERE id = %s AND sub = %s", [rid, sub]).rowcount
    if not n:
        raise HTTPException(404, "No existe ese recorrido")
    return {"ok": True}
