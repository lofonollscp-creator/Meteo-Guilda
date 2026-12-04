"""Rutas guardadas de cada persona (en su cuenta de Guilda Work): nombre, modo (a pie / coche) y de 2 a 10 puntos de paso; las importadas de un
GPX guardan además su traza (hasta MAX_TRAZA puntos), que usan el planificador, la ruta con meteo y el parte de salida.

Las usan las alertas en ruta (alertas.py) y el planificador de salidas por tramos (salidas.py). Las coordenadas se guardan con 4 decimales (~10 m):
son las que la persona eligió en el mapa. Se borran al borrar la cuenta y salen en la descarga de datos."""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import db, routing
from .account import current

router = APIRouter()
MAX_RUTAS = 20
MAX_TRAZA = 600


class PuntoIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


class RutaIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=80)
    modo: Literal["foot", "car", "sea"] = "foot"
    waypoints: list[PuntoIn] = Field(min_length=2, max_length=10)


def _limpia(w: list[PuntoIn]) -> list[dict]:
    return [{"lat": round(p.lat, 4), "lon": round(p.lon, 4), **({"nombre": p.nombre.strip()} if p.nombre and p.nombre.strip() else {})} for p in w]


class RutaGpxIn(BaseModel):
    gpx: str = Field(min_length=20, max_length=3_000_000)
    nombre: str | None = Field(None, max_length=80)
    modo: Literal["foot", "car", "sea"] = "foot"


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute("SELECT id, nombre, modo, waypoints, creada, distancia_km, traza IS NOT NULL AS tiene_traza FROM rutas_guardadas "
                            "WHERE sub = %s ORDER BY id", [sub]).fetchall()
    return [{**f, "creada": f["creada"].isoformat()} for f in filas]


def por_nombre(sub: str, nombre: str) -> dict | None:
    """La ruta guardada que mejor encaja con un nombre (igual, o que lo contiene): la usa el asistente («mi ruta de Garòs»)."""
    q = (nombre or "").strip().lower()
    if not q:
        return None
    with db.pool().connection() as con:
        filas = con.execute("SELECT id, nombre, modo, waypoints, traza, distancia_km FROM rutas_guardadas WHERE sub = %s ORDER BY id", [sub]).fetchall()
    return next((f for f in filas if f["nombre"].lower() == q), None) or next((f for f in filas if q in f["nombre"].lower() or f["nombre"].lower() in q), None)


def de_gpx(gpx: str) -> tuple[list[list[float]], list[dict], float, str | None]:
    """(traza ≤ MAX_TRAZA puntos, 10 puntos de paso repartidos, km, nombre del GPX). ValueError si no vale."""
    try:
        coords = routing.parse_gpx(gpx)
    except SyntaxError as e:                          # XML roto (ParseError hereda de SyntaxError)
        raise ValueError("El fichero no es un GPX válido") from e
    km = routing.cumulative_km(coords)[-1]
    if km < 0.05:
        raise ValueError("La ruta es demasiado corta")
    traza = [[round(a, 5), round(b, 5)] for a, b in routing.thin(coords, MAX_TRAZA)]
    n = min(10, len(traza))
    idx = sorted({round(i * (len(traza) - 1) / (n - 1)) for i in range(n)})
    wps = [{"lat": round(traza[i][0], 4), "lon": round(traza[i][1], 4)} for i in idx]
    return traza, wps, round(km, 2), routing.gpx_name(gpx)


def una(sub: str, rid: int) -> dict | None:
    with db.pool().connection() as con:
        return con.execute("SELECT id, nombre, modo, waypoints, traza, distancia_km FROM rutas_guardadas WHERE id = %s AND sub = %s", [rid, sub]).fetchone()


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM rutas_guardadas WHERE sub = %s", [sub]).rowcount


@router.get("/api/rutas")
def lista(request: Request):
    """Tus rutas guardadas."""
    return {"rutas": de_persona(current(request)["sub"]), "maximo": MAX_RUTAS}


@router.post("/api/rutas", status_code=201)
def guardar(request: Request, b: RutaIn):
    """Guarda una ruta (nombre, modo y puntos de paso). Con el mismo nombre, la sustituye."""
    sub = current(request)["sub"]
    nombre = b.nombre.strip()
    with db.pool().connection() as con:
        previa = con.execute("SELECT id FROM rutas_guardadas WHERE sub = %s AND lower(nombre) = lower(%s)", [sub, nombre]).fetchone()
        if previa:
            con.execute("UPDATE rutas_guardadas SET modo = %s, waypoints = %s, traza = NULL, distancia_km = NULL WHERE id = %s",
                        [b.modo, json.dumps(_limpia(b.waypoints)), previa["id"]])
            return {"id": previa["id"], "sustituida": True}
        if con.execute("SELECT count(*) AS n FROM rutas_guardadas WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_RUTAS:
            raise HTTPException(409, f"Máximo {MAX_RUTAS} rutas guardadas; borra alguna antes")
        rid = con.execute("INSERT INTO rutas_guardadas (sub, nombre, modo, waypoints) VALUES (%s,%s,%s,%s) RETURNING id",
                          [sub, nombre, b.modo, json.dumps(_limpia(b.waypoints))]).fetchone()["id"]
    return {"id": rid, "sustituida": False}


@router.post("/api/rutas/gpx", status_code=201)
def importar_gpx(request: Request, b: RutaGpxIn):
    """Guarda una ruta desde un GPX (track o ruta): se queda con su traza (≤ 600 puntos) y 10 puntos de paso para las alertas.
    Sin `nombre`, el del GPX. Con un nombre que ya tienes, la sustituye."""
    sub = current(request)["sub"]
    try:
        traza, wps, km, nombre_gpx = de_gpx(b.gpx)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    nombre = ((b.nombre or "").strip() or nombre_gpx or "Ruta importada")[:80]
    with db.pool().connection() as con:
        previa = con.execute("SELECT id FROM rutas_guardadas WHERE sub = %s AND lower(nombre) = lower(%s)", [sub, nombre]).fetchone()
        if previa:
            con.execute("UPDATE rutas_guardadas SET modo = %s, waypoints = %s, traza = %s, distancia_km = %s WHERE id = %s",
                        [b.modo, json.dumps(wps), json.dumps(traza), km, previa["id"]])
            rid, sust = previa["id"], True
        else:
            if con.execute("SELECT count(*) AS n FROM rutas_guardadas WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_RUTAS:
                raise HTTPException(409, f"Máximo {MAX_RUTAS} rutas guardadas; borra alguna antes")
            rid = con.execute("INSERT INTO rutas_guardadas (sub, nombre, modo, waypoints, traza, distancia_km) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                              [sub, nombre, b.modo, json.dumps(wps), json.dumps(traza), km]).fetchone()["id"]
            sust = False
    return {"id": rid, "nombre": nombre, "modo": b.modo, "distancia_km": km, "puntos": len(traza), "sustituida": sust}


@router.get("/api/rutas/{rid}")
def ver(request: Request, rid: int):
    r = una(current(request)["sub"], rid)
    if not r:
        raise HTTPException(404, "No existe esa ruta")
    return r


@router.delete("/api/rutas/{rid}")
def borrar(request: Request, rid: int):
    """Borra una ruta guardada (y las alertas que dependían de ella)."""
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        n = con.execute("DELETE FROM rutas_guardadas WHERE id = %s AND sub = %s", [rid, sub]).rowcount
        if n:
            con.execute("DELETE FROM alertas WHERE sub = %s AND tipo = 'ruta' AND (params->>'ruta_id')::bigint = %s", [sub, rid])
    if not n:
        raise HTTPException(404, "No existe esa ruta")
    return {"ok": True}
