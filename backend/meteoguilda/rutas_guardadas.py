"""Rutas guardadas de cada persona (en su cuenta de Guilda Work): nombre, modo (a pie / coche) y de 2 a 10 puntos de paso; las importadas de un
GPX guardan además su traza (hasta MAX_TRAZA puntos), que usan el planificador, la ruta con meteo y el parte de salida.

Las usan las alertas en ruta (alertas.py) y el planificador de salidas por tramos (salidas.py). Las coordenadas se guardan con 4 decimales (~10 m):
son las que la persona eligió en el mapa. Se borran al borrar la cuenta y salen en la descarga de datos."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import zipfile
from io import BytesIO
from typing import Literal
from urllib.parse import urljoin, urlparse

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import db, formatos_ruta, routing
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


class RutaImportIn(BaseModel):
    """Una ruta de Wikiloc, Strava, Komoot, Garmin… : el TEXTO del fichero (GPX, KML, TCX o GeoJSON) o un ENLACE directo a él."""
    texto: str | None = Field(None, min_length=20, max_length=6_000_000)
    url: str | None = Field(None, max_length=2000)
    nombre: str | None = Field(None, max_length=80)
    modo: Literal["foot", "car", "sea"] = "foot"


# Sitios que solo dejan bajar el fichero con la sesión de la persona: no se intenta (ni se rasca la página)
SITIOS_CON_SESION = {"wikiloc.com": "Wikiloc", "strava.com": "Strava", "strava.app.link": "Strava", "komoot.com": "Komoot", "komoot.de": "Komoot",
                     "alltrails.com": "AllTrails", "connect.garmin.com": "Garmin Connect", "outdooractive.com": "Outdooractive"}
MAX_BYTES = 6_000_000


def _sitio_con_sesion(host: str) -> str | None:
    return next((n for d, n in SITIOS_CON_SESION.items() if host == d or host.endswith("." + d)), None)


async def _es_publico(host: str) -> bool:
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        return False
    ips = {ipaddress.ip_address(i[4][0]) for i in infos}
    return bool(ips) and all(ip.is_global for ip in ips)


async def bajar(http, url: str) -> str:
    """Texto del fichero de un enlace público (sigue hasta 4 redirecciones, cada una comprobada; ≤ 6 MB; KMZ se descomprime).
    ValueError con un mensaje para la persona si no se puede."""
    for _ in range(5):
        u = urlparse(url.strip())
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("El enlace debe empezar por http:// o https://")
        sitio = _sitio_con_sesion(u.hostname.lower())
        if sitio:
            raise ValueError(f"{sitio} solo deja descargar el recorrido con tu sesión: descárgalo allí en GPX o KML y ábrelo con Meteo Guilda "
                             "(o compártelo con la app)")
        if not await _es_publico(u.hostname):
            raise ValueError("Ese enlace no apunta a una dirección pública")
        async with http.stream("GET", url, follow_redirects=False, timeout=20) as r:
            if r.is_redirect and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                continue
            if r.status_code >= 400:
                raise ValueError(f"El enlace respondió con un error {r.status_code}")
            datos = bytearray()
            async for trozo in r.aiter_bytes():
                datos += trozo
                if len(datos) > MAX_BYTES:
                    raise ValueError("El fichero del enlace es demasiado grande (máximo 6 MB)")
        return texto_de_bytes(bytes(datos))
    raise ValueError("El enlace redirige demasiadas veces")


def texto_de_bytes(datos: bytes) -> str:
    """Texto de un fichero de ruta; los KMZ (zip) se abren y se lee su .kml."""
    if datos[:2] == b"PK":
        try:
            with zipfile.ZipFile(BytesIO(datos)) as z:
                kml = next((n for n in z.namelist() if n.lower().endswith(".kml")), None)
                if not kml or z.getinfo(kml).file_size > MAX_BYTES:
                    raise ValueError("El KMZ no contiene un KML")
                datos = z.read(kml)
        except zipfile.BadZipFile as e:
            raise ValueError("El KMZ está dañado") from e
    return datos.decode("utf-8", errors="replace")


def de_texto(texto: str) -> tuple[list[list[float]], list[dict], float, str | None, str]:
    """(traza, puntos de paso, km, nombre, formato) de un GPX, KML, TCX o GeoJSON. ValueError si no vale."""
    leido = formatos_ruta.leer(texto)
    traza, wps, km = _traza([(p["lat"], p["lon"]) for p in leido["puntos"]])
    return traza, wps, km, leido["nombre"], leido["formato"]


def _traza(coords: list[tuple[float, float]]) -> tuple[list[list[float]], list[dict], float]:
    km = routing.cumulative_km(coords)[-1]
    if km < 0.05:
        raise ValueError("La ruta es demasiado corta")
    traza = [[round(a, 5), round(b, 5)] for a, b in routing.thin(coords, MAX_TRAZA)]
    n = min(10, len(traza))
    idx = sorted({round(i * (len(traza) - 1) / (n - 1)) for i in range(n)})
    wps = [{"lat": round(traza[i][0], 4), "lon": round(traza[i][1], 4)} for i in idx]
    return traza, wps, round(km, 2)


def de_gpx(gpx: str) -> tuple[list[list[float]], list[dict], float, str | None]:
    """(traza ≤ MAX_TRAZA puntos, 10 puntos de paso repartidos, km, nombre). Admite también KML, TCX y GeoJSON. ValueError si no vale."""
    traza, wps, km, nombre, _ = de_texto(gpx)
    return traza, wps, km, nombre


def guardar_traza(sub: str, nombre: str, modo: str, coords: list[tuple[float, float]] | None = None, *,
                  traza: list | None = None, wps: list | None = None, km: float | None = None) -> dict:
    """Guarda (o sustituye por nombre) una ruta con traza real. Lo usan importar y «guardar recorrido como ruta»."""
    if traza is None:
        try:
            traza, wps, km = _traza(coords or [])
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
    nombre = nombre.strip()[:80] or "Ruta importada"
    with db.pool().connection() as con:
        previa = con.execute("SELECT id FROM rutas_guardadas WHERE sub = %s AND lower(nombre) = lower(%s)", [sub, nombre]).fetchone()
        if previa:
            con.execute("UPDATE rutas_guardadas SET modo = %s, waypoints = %s, traza = %s, distancia_km = %s WHERE id = %s",
                        [modo, json.dumps(wps), json.dumps(traza), km, previa["id"]])
            rid, sust = previa["id"], True
        else:
            if con.execute("SELECT count(*) AS n FROM rutas_guardadas WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_RUTAS:
                raise HTTPException(409, f"Máximo {MAX_RUTAS} rutas guardadas; borra alguna antes")
            rid = con.execute("INSERT INTO rutas_guardadas (sub, nombre, modo, waypoints, traza, distancia_km) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                              [sub, nombre, modo, json.dumps(wps), json.dumps(traza), km]).fetchone()["id"]
            sust = False
    return {"id": rid, "nombre": nombre, "modo": modo, "distancia_km": km, "puntos": len(traza), "sustituida": sust}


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
    """Guarda una ruta desde un GPX (track o ruta; también KML, TCX o GeoJSON): se queda con su traza (≤ 600 puntos) y 10 puntos de paso
    para las alertas. Sin `nombre`, el del fichero. Con un nombre que ya tienes, la sustituye."""
    sub = current(request)["sub"]
    try:
        traza, wps, km, nombre_gpx = de_gpx(b.gpx)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    nombre = ((b.nombre or "").strip() or nombre_gpx or "Ruta importada")[:80]
    return guardar_traza(sub, nombre, b.modo, traza=traza, wps=wps, km=km)


@router.post("/api/rutas/importar", status_code=201)
async def importar(request: Request, b: RutaImportIn):
    """Importa una ruta de Wikiloc, Strava, Komoot, Garmin, AllTrails… desde el TEXTO del fichero (GPX, KML, KMZ ya leído, TCX o GeoJSON)
    o desde un ENLACE directo al fichero. Los enlaces de páginas que piden sesión (Wikiloc, Strava, Komoot…) no se pueden bajar:
    responde cómo hacerlo (descargar el GPX allí y abrirlo con la app)."""
    sub = current(request)["sub"]
    if not (b.texto or b.url):
        raise HTTPException(422, "Manda el texto del fichero o un enlace")
    try:
        texto = b.texto or await bajar(request.app.state.http, b.url or "")
        traza, wps, km, nombre_f, formato = await asyncio.to_thread(de_texto, texto)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    nombre = ((b.nombre or "").strip() or nombre_f or "Ruta importada")[:80]
    return {**guardar_traza(sub, nombre, b.modo, traza=traza, wps=wps, km=km), "formato": formato}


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
