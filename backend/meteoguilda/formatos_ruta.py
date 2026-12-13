"""Lectura de recorridos en los formatos en que los exportan Wikiloc, Strava, Komoot, Garmin, AllTrails o el propio iPhone:
GPX (track o ruta), KML/KMZ ya descomprimido (LineString o gx:Track de Google Earth y Wikiloc), TCX (Garmin/Strava) y GeoJSON
(LineString, MultiLineString, Feature o FeatureCollection).

Devuelve los puntos con altitud y hora si el fichero las trae, el nombre y el formato. Sin red ni base de datos: lo usan
rutas_guardadas (importar) y recorridos (subir una actividad grabada fuera de la app)."""
from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from datetime import datetime

MAX_PUNTOS = 20000


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _hora(s: str | None) -> str | None:
    if not s or not s.strip():
        return None
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00")).isoformat()
    except ValueError:
        return None


def _num(s) -> float | None:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _valido(lat, lon) -> bool:
    return lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0)


def detectar(texto: str) -> str:
    t = texto.lstrip("﻿ \t\r\n")[:2000].lower()
    if t.startswith("{") or t.startswith("["):
        return "geojson"
    if "<gpx" in t:
        return "gpx"
    if "<kml" in t:
        return "kml"
    if "<trainingcenterdatabase" in t:
        return "tcx"
    raise ValueError("Formato no reconocido: admite GPX, KML, TCX o GeoJSON")


def _nombre_xml(root, contenedores: tuple[str, ...]) -> str | None:
    for el in root.iter():
        if _tag(el) in contenedores:
            for ch in el:
                if _tag(ch) == "name" and (ch.text or "").strip():
                    return ch.text.strip()[:80]
    return None


def _gpx(root) -> tuple[list[dict], str | None]:
    pts = []
    nuevo_tramo = False
    for el in root.iter():
        if _tag(el) == "trkseg":
            # cada <trkseg> después del primero es un tramo tras una pausa
            nuevo_tramo = bool(pts)
        elif _tag(el) in ("trkpt", "rtept"):
            lat, lon = _num(el.attrib.get("lat")), _num(el.attrib.get("lon"))
            if not _valido(lat, lon):
                continue
            p = {"lat": lat, "lon": lon}
            for ch in el:
                if _tag(ch) == "ele" and _num(ch.text) is not None:
                    p["ele"] = _num(ch.text)
                elif _tag(ch) == "time" and _hora(ch.text):
                    p["t"] = _hora(ch.text)
            if nuevo_tramo:
                p["pausa"], nuevo_tramo = True, False
            pts.append(p)
    return pts, _nombre_xml(root, ("trk", "rte")) or _nombre_xml(root, ("metadata",))


def _kml(root) -> tuple[list[dict], str | None]:
    pts: list[dict] = []
    # gx:Track (Wikiloc, Google Earth): <when> y <gx:coord> «lon lat ele» en paralelo
    for tr in root.iter():
        if _tag(tr) != "Track":
            continue
        horas = [_hora(ch.text) for ch in tr if _tag(ch) == "when"]
        coords = [(ch.text or "").split() for ch in tr if _tag(ch) == "coord"]
        for i, c in enumerate(coords):
            lon, lat = (_num(c[0]), _num(c[1])) if len(c) >= 2 else (None, None)
            if _valido(lat, lon):
                p = {"lat": lat, "lon": lon}
                if len(c) > 2 and _num(c[2]) is not None:
                    p["ele"] = _num(c[2])
                if i < len(horas) and horas[i]:
                    p["t"] = horas[i]
                pts.append(p)
    if not pts:
        for ls in root.iter():
            if _tag(ls) != "LineString":
                continue
            for ch in ls:
                if _tag(ch) != "coordinates":
                    continue
                for trio in (ch.text or "").split():
                    c = trio.split(",")
                    lon, lat = (_num(c[0]), _num(c[1])) if len(c) >= 2 else (None, None)
                    if _valido(lat, lon):
                        p = {"lat": lat, "lon": lon}
                        if len(c) > 2 and _num(c[2]) not in (None, 0.0):
                            p["ele"] = _num(c[2])
                        pts.append(p)
    return pts, _nombre_xml(root, ("Placemark",)) or _nombre_xml(root, ("Document",))


def _tcx(root) -> tuple[list[dict], str | None]:
    pts = []
    for tp in root.iter():
        if _tag(tp) != "Trackpoint":
            continue
        p: dict = {}
        for ch in tp.iter():
            n = _tag(ch)
            if n == "LatitudeDegrees":
                p["lat"] = _num(ch.text)
            elif n == "LongitudeDegrees":
                p["lon"] = _num(ch.text)
            elif n == "AltitudeMeters" and _num(ch.text) is not None:
                p["ele"] = _num(ch.text)
            elif n == "Time" and _hora(ch.text):
                p["t"] = _hora(ch.text)
        if _valido(p.get("lat"), p.get("lon")):
            pts.append(p)
    nombre = next(((el.text or "").strip()[:80] for el in root.iter() if _tag(el) == "Name" and (el.text or "").strip()), None)
    return pts, nombre


def _geojson(texto: str) -> tuple[list[dict], str | None]:
    try:
        d = json.loads(texto)
    except ValueError as e:
        raise ValueError("El GeoJSON no es válido") from e
    pts: list[dict] = []
    nombre = None

    def linea(coords):
        for c in coords or []:
            if isinstance(c, list) and len(c) >= 2:
                lon, lat = _num(c[0]), _num(c[1])
                if _valido(lat, lon):
                    p = {"lat": lat, "lon": lon}
                    if len(c) > 2 and _num(c[2]) is not None:
                        p["ele"] = _num(c[2])
                    pts.append(p)

    def geom(g):
        if not isinstance(g, dict):
            return
        if g.get("type") == "LineString":
            linea(g.get("coordinates"))
        elif g.get("type") == "MultiLineString":
            for l in g.get("coordinates") or []:
                linea(l)
        elif g.get("type") == "GeometryCollection":
            for x in g.get("geometries") or []:
                geom(x)

    def feature(f):
        nonlocal nombre
        if not isinstance(f, dict):
            return
        nombre = nombre or ((f.get("properties") or {}).get("name") or None)
        geom(f.get("geometry"))

    if isinstance(d, dict) and d.get("type") == "FeatureCollection":
        for f in d.get("features") or []:
            feature(f)
    elif isinstance(d, dict) and d.get("type") == "Feature":
        feature(d)
    else:
        geom(d)
    return pts, (str(nombre)[:80] if nombre else None)


def leer(texto: str) -> dict:
    """{puntos: [{lat, lon, ele?, t?}], nombre, formato}. ValueError con un mensaje para la persona si no sirve."""
    formato = detectar(texto)
    if formato == "geojson":
        pts, nombre = _geojson(texto)
    else:
        try:
            root = ET.fromstring(texto.lstrip("﻿ \t\r\n").encode())
        except ET.ParseError as e:
            raise ValueError(f"El fichero no es un {formato.upper()} válido") from e
        pts, nombre = {"gpx": _gpx, "kml": _kml, "tcx": _tcx}[formato](root)
    if len(pts) < 2:
        raise ValueError("El fichero no contiene un recorrido (hacen falta al menos dos puntos)")
    if len(pts) > MAX_PUNTOS:
        paso = math.ceil(len(pts) / MAX_PUNTOS)
        pts = pts[::paso] + ([pts[-1]] if pts[-1] is not pts[::paso][-1] else [])
    return {"puntos": pts, "nombre": nombre, "formato": formato}
