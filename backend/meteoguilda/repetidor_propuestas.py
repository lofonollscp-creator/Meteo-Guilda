"""Repetidores aportados por la comunidad (paquete R3, dic-2026): proponer uno nuevo, corregir datos o avisar de una baja.

No hay ninguna lista oficial abierta de repetidores FM en España ni en Francia; quien los usa sabe cuáles funcionan. Las propuestas
quedan pendientes hasta que la administración las aprueba (MG_ADMIN_TOKEN): al aprobar, el repetidor se crea o corrige con
`source = "Comunidad"` (la sincronización con BrandMeister/HearHam no lo borra) o se da de baja. Cada persona ve las suyas; entran
en la exportación RGPD y se borran con la cuenta."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from . import radio, repeater_sources
from .account import current
from .db import pool

router = APIRouter()
MAX_PENDIENTES = 20
log = logging.getLogger("meteoguilda.propuestas")


def revisores() -> set[str]:
    """Cuentas que revisan propuestas (MG_ADMIN_SUBS): desde la app, el MCP o el asistente, con su sesión."""
    return {s.strip() for s in os.environ.get("MG_ADMIN_SUBS", "").split(",") if s.strip()}


def es_revisor(sub: str | None) -> bool:
    return bool(sub) and sub in revisores()


class DatosRep(BaseModel):
    callsign: str | None = Field(None, max_length=12)
    freq_mhz: float | None = Field(None, ge=28, le=1300)
    shift_khz: int | None = Field(None, ge=-100000, le=100000)
    tone_hz: float | None = Field(None, ge=50, le=260)
    mode: Literal["FM", "DMR", "D-STAR", "C4FM"] | None = None
    color_code: int | None = Field(None, ge=0, le=15)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    locator: str | None = Field(None, max_length=6)
    city: str | None = Field(None, max_length=60)


class PropuestaIn(BaseModel):
    accion: Literal["nuevo", "corregir", "baja"]
    repetidor: int | None = None
    datos: DatosRep = Field(default_factory=DatosRep)
    comentario: str | None = Field(None, max_length=500)

    @model_validator(mode="after")
    def _coherente(self):
        d = self.datos
        if self.accion == "nuevo":
            if not d.callsign or not d.freq_mhz:
                raise ValueError("Un repetidor nuevo necesita indicativo y frecuencia")
            if (d.lat is None or d.lon is None) and not d.locator:
                raise ValueError("Indica la posición (lat/lon o localizador)")
        elif self.repetidor is None:
            raise ValueError("Indica qué repetidor corriges o das de baja")
        return self


class Resolucion(BaseModel):
    aprobar: bool
    nota: str | None = Field(None, max_length=300)


def _posicion(d: dict) -> tuple[float, float, float | None] | None:
    if d.get("lat") is not None and d.get("lon") is not None:
        return d["lat"], d["lon"], None
    ll = repeater_sources.locator_latlon(d.get("locator") or "")
    return (ll[0], ll[1], 3.0 if len(d["locator"]) == 6 else 60.0) if ll else None


def crear(sub: str, p: PropuestaIn) -> dict:
    if p.repetidor is not None and not radio.get_repeater(p.repetidor, False):
        raise HTTPException(404, "Repetidor no encontrado")
    with pool().connection() as con:
        n = con.execute("SELECT count(*) AS n FROM repetidor_propuestas WHERE sub = %s AND estado = 'pendiente'", [sub]).fetchone()["n"]
        if n >= MAX_PENDIENTES:
            raise HTTPException(409, "Tienes demasiadas propuestas pendientes de revisar")
        r = con.execute("INSERT INTO repetidor_propuestas (sub, accion, repetidor, datos, comentario) VALUES (%s, %s, %s, %s, %s) "
                        "RETURNING id, estado, creado", [sub, p.accion, p.repetidor, json.dumps(p.datos.model_dump(exclude_none=True)),
                                                         (p.comentario or "").strip() or None]).fetchone()
    return {"id": r["id"], "estado": r["estado"], "creado": r["creado"].isoformat(),
            "nota": "Gracias: la revisaremos antes de publicarla. Puedes ver cómo va en «Mis propuestas»."}


def bajas() -> set[tuple[str, float]]:
    """(indicativo, MHz) dados de baja por la comunidad: la sincronización no los vuelve a traer."""
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT datos FROM repetidor_propuestas WHERE accion = 'baja' AND estado = 'aprobada'").fetchall()
    except Exception:  # noqa: BLE001
        return set()
    return {(f["datos"]["callsign"], round(float(f["datos"]["freq_mhz"]), 4)) for f in filas
            if f["datos"].get("callsign") and f["datos"].get("freq_mhz")}


def de_persona(sub: str, desde: datetime | None = None) -> list[dict]:
    """Las propuestas de una persona; con `desde`, solo las revisadas después (para avisar en la app)."""
    with pool().connection() as con:
        filas = con.execute("SELECT id, accion, repetidor, datos, comentario, estado, nota, creado, revisado FROM repetidor_propuestas "
                            "WHERE sub = %s AND (%s::timestamptz IS NULL OR revisado > %s) ORDER BY id DESC", [sub, desde, desde]).fetchall()
    return [{**f, "creado": f["creado"].isoformat(), "revisado": f["revisado"].isoformat() if f["revisado"] else None} for f in filas]


def borrar_de(sub: str) -> int:
    with pool().connection() as con:
        return con.execute("DELETE FROM repetidor_propuestas WHERE sub = %s", [sub]).rowcount


def pendientes(limite: int = 200) -> list[dict]:
    with pool().connection() as con:
        filas = con.execute("SELECT id, accion, repetidor, datos, comentario, creado FROM repetidor_propuestas WHERE estado = 'pendiente' "
                            "ORDER BY id LIMIT %s", [limite]).fetchall()
    return [{**f, "creado": f["creado"].isoformat()} for f in filas]


def resolver(pid: int, aprobar: bool, nota: str | None) -> dict:
    with pool().connection() as con:
        p = con.execute("SELECT * FROM repetidor_propuestas WHERE id = %s", [pid]).fetchone()
    if not p:
        raise HTTPException(404, "No existe esa propuesta")
    if p["estado"] != "pendiente":
        raise HTTPException(409, "Esa propuesta ya está revisada")
    rid = None
    if aprobar:
        d = p["datos"] or {}
        if p["accion"] == "baja":
            base = radio.get_repeater(p["repetidor"], False)
            with pool().connection() as con:
                if base:      # se apunta qué era para que la próxima sincronización no lo vuelva a traer
                    con.execute("UPDATE repetidor_propuestas SET datos = datos || %s WHERE id = %s",
                                [json.dumps({"callsign": base["callsign"], "freq_mhz": base["freq_mhz"]}), pid])
                con.execute("DELETE FROM repeaters WHERE id = %s", [p["repetidor"]])
        else:
            base = radio.get_repeater(p["repetidor"], False) if p["repetidor"] else {}
            if p["repetidor"] and not base:
                raise HTTPException(404, "Repetidor no encontrado")
            pos = _posicion(d) or ((base["lat"], base["lon"], base.get("precision_km")) if base else None)
            if not pos:
                raise HTTPException(422, "Indica la posición (lat/lon o localizador)")
            f = d.get("freq_mhz") or base.get("freq_mhz")
            nuevo = {"name": base.get("name") or d.get("city") or d.get("callsign"), "callsign": (d.get("callsign") or base.get("callsign")).upper(),
                     "band": repeater_sources.band_of(f), "freq_mhz": f,
                     "shift_khz": d.get("shift_khz", base.get("shift_khz")), "tone_hz": d.get("tone_hz", base.get("tone_hz")),
                     "mode": d.get("mode") or base.get("mode") or "FM", "color_code": d.get("color_code", base.get("color_code")),
                     "city": d.get("city") or base.get("city"), "network": base.get("network"), "dmr_id": base.get("dmr_id"),
                     "power_w": base.get("power_w"), "website": base.get("website"), "lat": pos[0], "lon": pos[1],
                     "source": "Comunidad"}
            with pool().connection() as con:
                if p["repetidor"] and (base.get("freq_mhz") != f or base.get("callsign") != nuevo["callsign"]):
                    con.execute("DELETE FROM repeaters WHERE id = %s", [p["repetidor"]])
            rid = radio.upsert_repeater(nuevo)
            with pool().connection() as con:
                con.execute("UPDATE repeaters SET precision_km = %s, coverage = NULL, coverage_at = NULL WHERE id = %s", [pos[2], rid])
    with pool().connection() as con:
        con.execute("UPDATE repetidor_propuestas SET estado = %s, nota = %s, revisado = now() WHERE id = %s",
                    ["aprobada" if aprobar else "rechazada", (nota or "").strip() or None, pid])
    avisar(p, aprobar, nota)
    return {"id": pid, "estado": "aprobada" if aprobar else "rechazada", "repetidor": rid}


def _que(p: dict) -> str:
    d = p.get("datos") or {}
    q = " ".join(str(x) for x in (d.get("callsign"), f"{d['freq_mhz']:g} MHz" if d.get("freq_mhz") else None) if x)
    return {"nuevo": "El repetidor", "corregir": "La corrección de", "baja": "La baja de"}[p["accion"]] + (f" {q}" if q else f" #{p.get('repetidor')}")


def avisar(p: dict, aprobar: bool, nota: str | None) -> int:
    """Push a los dispositivos de quien la propuso (si tiene las notificaciones activadas). Nunca hace fallar la revisión."""
    from . import push
    try:
        with pool().connection() as con:
            subs = con.execute("SELECT endpoint FROM push_subs WHERE sub = %s", [p["sub"]]).fetchall()
            n = 0
            for s in subs:
                n += push.encolar(con, s["endpoint"], "Propuesta de repetidor " + ("aprobada" if aprobar else "rechazada"),
                                  _que(p) + (" ya está publicado." if aprobar and p["accion"] != "baja" else " se ha aplicado." if aprobar
                                             else " no se ha publicado.") + (f" {nota.strip()}" if nota and nota.strip() else ""),
                                  "/#/radio/repetidores", clave=f"prop:{p['id']}")
            return n
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo avisar de la propuesta %s: %s", p.get("id"), e)
        return 0


# ---------- API ----------
@router.post("/api/repetidores/propuestas")
async def proponer(request: Request, p: PropuestaIn):
    """Propón un repetidor nuevo (indicativo, frecuencia y posición o localizador), una corrección (repetidor = id, datos nuevos)
    o una baja. Se publica cuando lo revisa la administración."""
    sub = current(request)["sub"]
    return await asyncio.to_thread(crear, sub, p)


@router.get("/api/repetidores/propuestas/mias")
async def mias(request: Request, desde: datetime | None = None):
    """Tus propuestas de repetidores y en qué estado están (pendiente, aprobada, rechazada). Con `desde` (ISO 8601), solo las
    revisadas después: la app lo usa para avisarte. `revisor` dice si tu cuenta puede revisar las de los demás."""
    sub = current(request)["sub"]
    return {"propuestas": await asyncio.to_thread(de_persona, sub, desde), "revisor": es_revisor(sub)}


def _revisor(request: Request) -> None:
    if not es_revisor(current(request)["sub"]):
        raise HTTPException(403, "Solo las cuentas de revisión pueden ver y resolver propuestas")


@router.get("/api/repetidores/propuestas/revision")
async def revision_lista(request: Request):
    """Propuestas pendientes de revisar (cuentas de revisión, MG_ADMIN_SUBS)."""
    _revisor(request)
    return {"propuestas": await asyncio.to_thread(pendientes)}


@router.post("/api/repetidores/propuestas/revision/{pid}")
async def revision_resolver(request: Request, pid: int, r: Resolucion):
    """Aprueba (publica el repetidor y avisa a quien lo propuso) o rechaza una propuesta (cuentas de revisión)."""
    _revisor(request)
    return await asyncio.to_thread(resolver, pid, r.aprobar, r.nota)


@router.get("/api/admin/repetidores/propuestas")
async def admin_lista(x_admin_token: str | None = Header(None)):
    """Propuestas pendientes de revisar (solo administración)."""
    from .main import _admin
    _admin(x_admin_token)
    return {"propuestas": await asyncio.to_thread(pendientes)}


@router.post("/api/admin/repetidores/propuestas/{pid}")
async def admin_resolver(pid: int, r: Resolucion, x_admin_token: str | None = Header(None)):
    """Aprueba (publica el repetidor) o rechaza una propuesta (solo administración)."""
    from .main import _admin
    _admin(x_admin_token)
    return await asyncio.to_thread(resolver, pid, r.aprobar, r.nota)
