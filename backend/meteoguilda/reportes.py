"""Observaciones de las personas: «aquí llueve / nieva / hay niebla / graniza», en un toque y con foto opcional.

Se ven 6 h (las demás personas las ven con la posición redondeada a ~1 km y sin saber quién las envió) y se borran a los 7 días.
La foto se guarda sin metadatos (se quitan los bloques EXIF/XMP del JPEG, donde va la posición GPS). Tope de 20 al día por persona.
Las usan la herramienta `observaciones` del asistente, el MCP (`report_observation`, `get_user_reports`) y la app."""
from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import db
from .account import current

router = APIRouter()
VISIBLE_H, RETENCION_DIAS, MAX_DIA, MAX_FOTO = 6, 7, 20, 2_000_000

TIPOS: dict[str, str] = {
    "despejado": "Despejado", "nubes": "Nublado", "llovizna": "Llovizna", "lluvia": "Lluvia", "chubasco": "Chubasco fuerte",
    "nieve": "Nieve", "aguanieve": "Aguanieve", "granizo": "Granizo", "niebla": "Niebla", "tormenta": "Tormenta (truenos o rayos)",
    "viento": "Viento fuerte", "helada": "Helada o hielo en el suelo", "calima": "Calima o polvo",
}
Tipo = Literal["despejado", "nubes", "llovizna", "lluvia", "chubasco", "nieve", "aguanieve", "granizo", "niebla", "tormenta", "viento", "helada", "calima"]


class ReporteIn(BaseModel):
    tipo: Tipo
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    intensidad: int | None = Field(None, ge=1, le=3)        # 1 débil, 2 moderada, 3 fuerte
    texto: str | None = Field(None, max_length=140)
    foto: str | None = Field(None, max_length=2_800_000)   # data URL JPEG


def quitar_metadatos(jpeg: bytes) -> bytes:
    """El JPEG sin bloques APP1-APP15 ni comentarios (EXIF con GPS, XMP…). ValueError si no es un JPEG."""
    if jpeg[:2] != b"\xff\xd8":
        raise ValueError("La foto debe ser JPEG")
    out, i = bytearray(b"\xff\xd8"), 2
    while i + 4 <= len(jpeg):
        if jpeg[i] != 0xFF:
            raise ValueError("La foto JPEG está dañada")
        marca = jpeg[i + 1]
        if marca == 0xDA:                                   # empieza la imagen: el resto se copia tal cual
            out += jpeg[i:]
            return bytes(out)
        largo = int.from_bytes(jpeg[i + 2:i + 4], "big")
        trozo = jpeg[i:i + 2 + largo]
        if not (0xE1 <= marca <= 0xEF or marca == 0xFE):   # APP0 (JFIF) se queda; APP1..APP15 y COM fuera
            out += trozo
        i += 2 + largo
    raise ValueError("La foto JPEG está dañada")


def _foto(data_url: str | None) -> bytes | None:
    if not data_url:
        return None
    m = re.fullmatch(r"data:image/jpe?g;base64,([A-Za-z0-9+/=\s]+)", data_url)
    if not m:
        raise HTTPException(422, "La foto debe ser JPEG")
    raw = base64.b64decode(m.group(1))
    if len(raw) > MAX_FOTO:
        raise HTTPException(413, "La foto pesa demasiado (máx. 2 MB)")
    try:
        return quitar_metadatos(raw)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


def _vista(f: dict, sub: str | None, ahora: datetime) -> dict:
    return {"id": f["id"], "tipo": f["tipo"], "tipo_texto": TIPOS.get(f["tipo"], f["tipo"]), "intensidad": f["intensidad"], "texto": f["texto"],
            "lat": round(f["lat"], 2), "lon": round(f["lon"], 2), "hora": f["creado"].isoformat(),
            "hace_min": max(0, round((ahora - f["creado"]).total_seconds() / 60)), "dist_km": round(f["dist_m"] / 1000, 1) if f.get("dist_m") is not None else None,
            "foto": f"/api/observaciones/{f['id']}/foto" if f["con_foto"] else None, "mia": bool(sub) and f["sub"] == sub}


def crear(sub: str, b: ReporteIn) -> dict:
    foto = _foto(b.foto)
    with db.pool().connection() as con:
        con.execute("DELETE FROM reportes WHERE creado < now() - make_interval(days => %s)", [RETENCION_DIAS])
        if con.execute("SELECT count(*) AS n FROM reportes WHERE sub = %s AND creado > now() - interval '1 day'", [sub]).fetchone()["n"] >= MAX_DIA:
            raise HTTPException(429, f"Máximo {MAX_DIA} observaciones al día")
        f = con.execute(
            "INSERT INTO reportes (sub, tipo, intensidad, texto, lat, lon, geom, foto) VALUES (%s,%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) "
            "RETURNING id, sub, tipo, intensidad, texto, lat, lon, creado, foto IS NOT NULL AS con_foto",
            [sub, b.tipo, b.intensidad, (b.texto or "").strip() or None, round(b.lat, 3), round(b.lon, 3), round(b.lon, 3), round(b.lat, 3), foto]).fetchone()
    return _vista(f, sub, datetime.now(timezone.utc))


def cerca(lat: float, lon: float, km: float = 30, horas: float = VISIBLE_H, sub: str | None = None, n: int = 30) -> list[dict]:
    """Observaciones de las últimas `horas` a ≤ km, de más reciente a más antigua."""
    with db.pool().connection() as con:
        filas = con.execute(
            "SELECT id, sub, tipo, intensidad, texto, lat, lon, creado, foto IS NOT NULL AS con_foto, "
            "ST_Distance(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) AS dist_m FROM reportes "
            "WHERE creado > now() - make_interval(mins => %s) AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) "
            "ORDER BY creado DESC LIMIT %s",
            [lon, lat, int(horas * 60), lon, lat, km * 1000, n]).fetchall()
    ahora = datetime.now(timezone.utc)
    return [_vista(f, sub, ahora) for f in filas]


def resumen(lista: list[dict]) -> str | None:
    """Una frase: «3 personas: lluvia (2), granizo (1) en la última hora y media»."""
    if not lista:
        return None
    cuenta: dict[str, int] = {}
    for r in lista:
        cuenta[r["tipo_texto"].lower()] = cuenta.get(r["tipo_texto"].lower(), 0) + 1
    partes = ", ".join(f"{t} ({n})" for t, n in sorted(cuenta.items(), key=lambda x: -x[1]))
    mas_vieja = max(r["hace_min"] for r in lista)
    return f"{len(lista)} {'observación' if len(lista) == 1 else 'observaciones'} de personas en las últimas {max(1, round(mas_vieja / 60))} h: {partes}"


def _sub_o_none(request: Request) -> str | None:
    try:
        return current(request)["sub"]
    except HTTPException:
        return None


# ---------- API ----------
@router.post("/api/observaciones", status_code=201)
def enviar(request: Request, b: ReporteIn):
    """Envía lo que ves ahora donde estás (tipo, intensidad 1-3, texto corto y foto JPEG opcional). Las demás personas lo ven 6 h,
    con la posición redondeada a ~1 km y sin tu nombre."""
    from .main import limit
    limit(request, "reporte")
    return crear(current(request)["sub"], b)


@router.get("/api/observaciones")
def ver_cerca(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), km: float = Query(30, gt=0, le=150),
              horas: float = Query(VISIBLE_H, gt=0, le=VISIBLE_H)):
    """Observaciones de personas cerca (últimas 6 h como mucho)."""
    lista = cerca(lat, lon, km, horas, _sub_o_none(request))
    return {"observaciones": lista, "resumen": resumen(lista), "tipos": TIPOS}


@router.get("/api/observaciones/mias")
def mias(request: Request):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        filas = con.execute("SELECT id, sub, tipo, intensidad, texto, lat, lon, creado, foto IS NOT NULL AS con_foto FROM reportes WHERE sub = %s "
                            "ORDER BY creado DESC LIMIT 100", [sub]).fetchall()
    ahora = datetime.now(timezone.utc)
    return {"observaciones": [_vista(f, sub, ahora) for f in filas]}


@router.get("/api/observaciones/{rid}/foto")
def foto(rid: int):
    with db.pool().connection() as con:
        f = con.execute("SELECT foto FROM reportes WHERE id = %s AND foto IS NOT NULL AND creado > now() - make_interval(hours => %s)",
                        [rid, VISIBLE_H]).fetchone()
    if not f:
        raise HTTPException(404, "Esa foto no existe o ya no se muestra")
    return Response(bytes(f["foto"]), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})


@router.delete("/api/observaciones/{rid}")
def borrar(request: Request, rid: int):
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM reportes WHERE id = %s AND sub = %s", [rid, current(request)["sub"]]).rowcount:
            raise HTTPException(404, "No existe esa observación")
    return {"ok": True}


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM reportes WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        return [{"tipo": f["tipo"], "intensidad": f["intensidad"], "texto": f["texto"], "lat": f["lat"], "lon": f["lon"], "hora": f["creado"].isoformat(),
                 "con_foto": f["con_foto"]}
                for f in con.execute("SELECT tipo, intensidad, texto, lat, lon, creado, foto IS NOT NULL AS con_foto FROM reportes WHERE sub = %s ORDER BY creado",
                                     [sub]).fetchall()]
