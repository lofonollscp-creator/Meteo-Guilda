"""Conversaciones con el asistente guardadas en la cuenta (Guilda Work), para verlas en todos los dispositivos (app de iPhone, web) y desde el MCP.

Las sube el propio cliente cuando la persona activa «Guardar en tu cuenta» (la app lo pregunta; nada se sube sin ese paso). El asistente puede buscar en
ellas («lo que hablamos de la ruta del sábado») con la herramienta `conversaciones`.

Privacidad y límites (como la memoria del asistente, memoria.py): solo texto (las fotos NO se guardan: se quedan en el dispositivo), como mucho
MAX_CONV conversaciones de MAX_MSGS mensajes; al pasar del máximo se borran las más antiguas sin fijar. Caducan a los RETENCION_DIAS sin tocarse.
Se borran al borrar la cuenta (DELETE /api/me) y salen en la descarga de datos (/api/me/datos)."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import db
from .account import current

router = APIRouter()
MAX_CONV, MAX_MSGS, MAX_TEXTO, RETENCION_DIAS = 200, 120, 12_000, 365
MAX_BYTES = 600_000


class MensajeIn(BaseModel):
    rol: Literal["user", "assistant"]
    texto: str = Field(max_length=MAX_TEXTO)
    fecha: datetime | None = None
    modelo: str | None = Field(None, max_length=80)
    fuentes: list[str] = Field(default_factory=list, max_length=12)
    foto: bool = False                 # llevaba foto (que no se sube): solo para mostrar el icono


class ConversacionIn(BaseModel):
    titulo: str | None = Field(None, max_length=120)
    fijada: bool = False
    mensajes: list[MensajeIn] = Field(min_length=1, max_length=MAX_MSGS)
    actualizada: datetime | None = None      # la del dispositivo: si el servidor tiene una más reciente, no se pisa


class ConversacionPatch(BaseModel):
    titulo: str | None = Field(None, max_length=120)
    fijada: bool | None = None


def _limpio(t: str | None, n: int) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", t or "").strip()[:n]


def _uuid(cid: str) -> str:
    try:
        return str(uuid.UUID(cid))
    except ValueError as e:
        raise HTTPException(422, "Identificador de conversación no válido (UUID)") from e


def _utc(d: datetime | None) -> datetime:
    if d is None:
        return datetime.now(timezone.utc)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _caducar(con, sub: str) -> None:
    con.execute("DELETE FROM conversaciones WHERE sub = %s AND actualizada < %s", [sub, datetime.now(timezone.utc) - timedelta(days=RETENCION_DIAS)])


def _resumen(f: dict) -> dict:
    msgs = f["mensajes"] or []
    primera = next((m["texto"] for m in msgs if m.get("rol") == "user"), "")
    ultima = next((m["texto"] for m in reversed(msgs) if m.get("rol") == "assistant"), "")
    return {"id": str(f["id"]), "titulo": f["titulo"] or _limpio(primera, 60) or "Conversación", "fijada": f["fijada"],
            "mensajes": len(msgs), "fotos": sum(1 for m in msgs if m.get("foto")), "pregunta": _limpio(primera, 140), "respuesta": _limpio(ultima, 160),
            "actualizada": f["actualizada"].isoformat(), "creada": f["creada"].isoformat()}


def listar(sub: str, q: str = "", limite: int = 50) -> list[dict]:
    q = _limpio(q, 80)
    with db.pool().connection() as con:
        _caducar(con, sub)
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            filas = con.execute("SELECT * FROM conversaciones WHERE sub = %s AND (titulo ILIKE %s OR mensajes::text ILIKE %s) "
                                "ORDER BY fijada DESC, actualizada DESC LIMIT %s", [sub, like, like, limite]).fetchall()
        else:
            filas = con.execute("SELECT * FROM conversaciones WHERE sub = %s ORDER BY fijada DESC, actualizada DESC LIMIT %s", [sub, limite]).fetchall()
    return [_resumen(f) for f in filas]


def una(sub: str, cid: str) -> dict | None:
    with db.pool().connection() as con:
        f = con.execute("SELECT * FROM conversaciones WHERE sub = %s AND id = %s", [sub, _uuid(cid)]).fetchone()
    return {**_resumen(f), "mensajes": f["mensajes"]} if f else None


def buscar(sub: str, consulta: str, n: int = 5) -> dict:
    """Para el asistente: las conversaciones que encajan, con los fragmentos donde sale lo buscado (no la conversación entera)."""
    q = _limpio(consulta, 80)
    res = []
    for c in listar(sub, q, n):
        full = una(sub, c["id"]) or {}
        trozos = []
        for m in full.get("mensajes") or []:
            t = m.get("texto") or ""
            i = t.lower().find(q.lower()) if q else 0
            if i >= 0 and (q or m.get("rol") == "assistant"):
                trozos.append({"rol": m.get("rol"), "fecha": m.get("fecha"), "texto": ("…" if i > 80 else "") + t[max(0, i - 80):i + 220]})
            if len(trozos) >= 3:
                break
        res.append({"titulo": c["titulo"], "actualizada": c["actualizada"], "fragmentos": trozos})
    return {"conversaciones": res, "nota": "Son conversaciones que la persona guardó en su cuenta; cítalas por su título y fecha."}


def de_persona(sub: str) -> list[dict]:
    """Para el acceso/portabilidad de datos."""
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM conversaciones WHERE sub = %s ORDER BY creada", [sub]).fetchall()
    return [{**_resumen(f), "mensajes": f["mensajes"]} for f in filas]


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM conversaciones WHERE sub = %s", [sub]).rowcount


@router.get("/api/conversaciones")
def lista(request: Request, q: str = Query("", max_length=80), limite: int = Query(50, ge=1, le=MAX_CONV)):
    """Tus conversaciones con el asistente guardadas en la cuenta (fijadas primero, luego las más recientes). `q` busca en el título y el texto."""
    return {"conversaciones": listar(current(request)["sub"], q, limite), "maximo": MAX_CONV}


@router.get("/api/conversaciones/{cid}")
def ver(request: Request, cid: str):
    """Una conversación completa (mensajes de texto; las fotos no se guardan)."""
    c = una(current(request)["sub"], cid)
    if not c:
        raise HTTPException(404, "No existe esa conversación")
    return c


@router.put("/api/conversaciones/{cid}")
def guardar(request: Request, cid: str, b: ConversacionIn):
    """Crea o sustituye una conversación (el id lo pone el dispositivo). Si la del servidor es más reciente que `actualizada`, no se pisa."""
    sub, cid = current(request)["sub"], _uuid(cid)
    msgs = [{"rol": m.rol, "texto": _limpio(m.texto, MAX_TEXTO), "fecha": _utc(m.fecha).isoformat(), **({"modelo": _limpio(m.modelo, 80)} if m.modelo else {}),
             **({"fuentes": [_limpio(x, 40) for x in m.fuentes]} if m.fuentes else {}), **({"foto": True} if m.foto else {})} for m in b.mensajes]
    datos = json.dumps(msgs, ensure_ascii=False)
    if len(datos.encode()) > MAX_BYTES:
        raise HTTPException(413, "Conversación demasiado larga para guardarla en la cuenta")
    act = _utc(b.actualizada)
    with db.pool().connection() as con:
        with con.transaction():
            r = con.execute("INSERT INTO conversaciones (sub, id, titulo, fijada, mensajes, actualizada) VALUES (%s,%s,%s,%s,%s,%s) "
                            "ON CONFLICT (sub, id) DO UPDATE SET titulo = EXCLUDED.titulo, fijada = EXCLUDED.fijada, mensajes = EXCLUDED.mensajes, "
                            "actualizada = EXCLUDED.actualizada WHERE conversaciones.actualizada <= EXCLUDED.actualizada RETURNING id",
                            [sub, cid, _limpio(b.titulo, 120) or None, b.fijada, datos, act]).fetchone()
            # al pasar del máximo se van las más antiguas sin fijar
            con.execute("DELETE FROM conversaciones WHERE sub = %s AND id IN (SELECT id FROM conversaciones WHERE sub = %s AND NOT fijada "
                        "ORDER BY actualizada DESC OFFSET %s)", [sub, sub, MAX_CONV])
    return {"id": cid, "guardada": bool(r)}


@router.patch("/api/conversaciones/{cid}")
def cambiar(request: Request, cid: str, b: ConversacionPatch):
    """Renombra (`titulo`; vacío vuelve a la primera pregunta) o fija/desfija una conversación."""
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        f = con.execute("UPDATE conversaciones SET titulo = CASE WHEN %s THEN %s ELSE titulo END, fijada = coalesce(%s, fijada), actualizada = now() "
                        "WHERE sub = %s AND id = %s RETURNING *", [b.titulo is not None, _limpio(b.titulo, 120) or None, b.fijada, sub, _uuid(cid)]).fetchone()
    if not f:
        raise HTTPException(404, "No existe esa conversación")
    return _resumen(f)


@router.delete("/api/conversaciones/{cid}")
def borrar(request: Request, cid: str):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM conversaciones WHERE sub = %s AND id = %s", [sub, _uuid(cid)]).rowcount:
            raise HTTPException(404, "No existe esa conversación")
    return {"ok": True}


@router.delete("/api/conversaciones")
def borrar_todas(request: Request):
    """Borra todas tus conversaciones guardadas en la cuenta (las del dispositivo no se tocan)."""
    return {"borradas": borrar_de(current(request)["sub"])}
