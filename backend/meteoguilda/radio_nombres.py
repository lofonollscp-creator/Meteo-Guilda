"""Nombres de emisoras FM aportados por la comunidad (paquete N-radio, dic-2026).

Los datos oficiales de España (MTDFP) dan la frecuencia, la potencia y el centro de las FM locales, pero no qué radio es (RAC1, SER,
COPE…). Quien la oye lo sabe: propone «en este centro, el 87.7 es RAC1»; queda pendiente hasta que una cuenta de revisión
(MG_ADMIN_SUBS) la aprueba. Al aprobar, la emisora toma ese nombre (fuente «Comunidad») y ya se encuentra al buscar la radio, en
«Qué se oye aquí», en la sintonía por el camino y en las memorias FM. Se avisa por push a quien la propuso y, al llegar una nueva, a
las cuentas de revisión. Cada persona ve las suyas; entran en la exportación RGPD y se borran con la cuenta."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import radiodifusion as rd
from .account import current
from .db import pool
from .repetidor_propuestas import MAX_PENDIENTES, Resolucion, _revisor, es_revisor, revisores

router = APIRouter()
log = logging.getLogger("meteoguilda.radio_nombres")
_aplicados = False


class NombreIn(BaseModel):
    mhz: float = Field(ge=87.5, le=108)
    nombre: str = Field(min_length=2, max_length=40)
    sitio: str | None = Field(None, max_length=40)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    comentario: str | None = Field(None, max_length=500)


def _emision(s: dict, mhz: float) -> dict | None:
    return next((e for e in s.get("emisoras", []) if abs(e["mhz"] - mhz) < 0.06), None)


def localizar(sitio: str | None, lat: float | None, lon: float | None, mhz: float) -> dict:
    """El centro que emite en esa frecuencia: el indicado o, con un punto, el más cercano (hasta 60 km)."""
    if sitio:
        s = rd._por_id().get(sitio)
        if not s:
            raise HTTPException(404, "Centro emisor no encontrado")
        if not _emision(s, mhz):
            raise HTTPException(422, "Ese centro no emite en esa frecuencia")
        return s
    if lat is None or lon is None:
        raise HTTPException(422, "Indica el centro emisor o el punto (lat y lon)")
    cand = sorted(((rd.km(lat, lon, s["lat"], s["lon"]), s) for s in rd.datos()["sitios"]
                   if abs(s["lat"] - lat) < 0.6 and abs(s["lon"] - lon) < 0.8 and _emision(s, mhz)), key=lambda x: x[0])
    if not cand or cand[0][0] > 60:
        raise HTTPException(404, "No hay ninguna emisora en esa frecuencia cerca de ese punto")
    return cand[0][1]


def crear(sub: str, p: NombreIn) -> dict:
    s = localizar(p.sitio, p.lat, p.lon, p.mhz)
    e = _emision(s, p.mhz)
    if e.get("nombre") and e.get("fuente_nombre") != "Comunidad":
        raise HTTPException(409, "Esa emisora ya tiene nombre en los datos oficiales")
    nombre = " ".join(p.nombre.split())
    with pool().connection() as con:
        n = con.execute("SELECT count(*) AS n FROM radio_nombres WHERE sub = %s AND estado = 'pendiente'", [sub]).fetchone()["n"]
        if n >= MAX_PENDIENTES:
            raise HTTPException(409, "Tienes demasiadas propuestas pendientes de revisar")
        r = con.execute("INSERT INTO radio_nombres (sub, sitio, mhz, nombre, comentario) VALUES (%s, %s, %s, %s, %s) "
                        "RETURNING id, estado, creado", [sub, s["id"], e["mhz"], nombre, (p.comentario or "").strip() or None]).fetchone()
    avisar_revisores(nombre, e["mhz"], s.get("nombre"))
    return {"id": r["id"], "estado": r["estado"], "creado": r["creado"].isoformat(), "sitio": s["id"], "centro": s.get("nombre"),
            "mhz": e["mhz"], "nombre": nombre,
            "nota": "Gracias: la revisaremos antes de publicarla. Puedes ver cómo va en «Mis propuestas»."}


def _fila(f: dict) -> dict:
    s = rd._por_id().get(f["sitio"]) or {}
    return {**f, "centro": s.get("nombre"), "provincia": s.get("prov"), "creado": f["creado"].isoformat(),
            "revisado": f["revisado"].isoformat() if f.get("revisado") else None}


def de_persona(sub: str, desde: datetime | None = None) -> list[dict]:
    with pool().connection() as con:
        filas = con.execute("SELECT id, sitio, mhz, nombre, comentario, estado, nota, creado, revisado FROM radio_nombres "
                            "WHERE sub = %s AND (%s::timestamptz IS NULL OR revisado > %s) ORDER BY id DESC", [sub, desde, desde]).fetchall()
    return [_fila(f) for f in filas]


def borrar_de(sub: str) -> int:
    with pool().connection() as con:
        return con.execute("DELETE FROM radio_nombres WHERE sub = %s", [sub]).rowcount


def pendientes(limite: int = 200) -> list[dict]:
    with pool().connection() as con:
        filas = con.execute("SELECT id, sitio, mhz, nombre, comentario, creado, NULL::timestamptz AS revisado FROM radio_nombres "
                            "WHERE estado = 'pendiente' ORDER BY id LIMIT %s", [limite]).fetchall()
    out = []
    for f in filas:
        x = _fila(f)
        x.pop("revisado", None)
        s = rd._por_id().get(f["sitio"]) or {}
        e = _emision(s, f["mhz"]) or {}
        x["actual"] = e.get("nombre") or rd.RED.get(e.get("red"), e.get("red"))
        out.append(x)
    return out


def _poner(sitio: str, mhz: float, nombre: str) -> bool:
    s = rd._por_id().get(sitio)
    e = _emision(s, mhz) if s else None
    if not e or (e.get("nombre") and e.get("fuente_nombre") != "Comunidad"):
        return False
    e["nombre"], e["fuente_nombre"] = nombre, "Comunidad"
    return True


def _refrescar_indices() -> None:
    rd._indice.cache_clear()
    rd._nombres.cache_clear()


def aplicar(forzar: bool = False) -> int:
    """Pone a las emisoras los nombres aprobados. Se llama al arrancar y en la vuelta horaria (solo hace algo si aún no pudo)."""
    global _aplicados
    if _aplicados and not forzar:
        return 0
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT DISTINCT ON (sitio, mhz) sitio, mhz, nombre FROM radio_nombres WHERE estado = 'aprobada' "
                                "ORDER BY sitio, mhz, revisado DESC").fetchall()
    except Exception as e:  # noqa: BLE001
        log.info("nombres de la comunidad: %s", e)
        return 0
    _aplicados = True
    n = sum(_poner(f["sitio"], f["mhz"], f["nombre"]) for f in filas)
    if n:
        _refrescar_indices()
    return n


def resolver(pid: int, aprobar: bool, nota: str | None) -> dict:
    with pool().connection() as con:
        p = con.execute("SELECT * FROM radio_nombres WHERE id = %s", [pid]).fetchone()
    if not p:
        raise HTTPException(404, "No existe esa propuesta")
    if p["estado"] != "pendiente":
        raise HTTPException(409, "Esa propuesta ya está revisada")
    with pool().connection() as con:
        con.execute("UPDATE radio_nombres SET estado = %s, nota = %s, revisado = now() WHERE id = %s",
                    ["aprobada" if aprobar else "rechazada", (nota or "").strip() or None, pid])
    if aprobar and _poner(p["sitio"], p["mhz"], p["nombre"]):
        _refrescar_indices()
    avisar(p, aprobar, nota)
    if aprobar:
        from . import radio_cambios
        radio_cambios.avisar([radio_cambios.de_nombre(p["sitio"], p["mhz"], p["nombre"])])
    return {"id": pid, "estado": "aprobada" if aprobar else "rechazada", "nombre": p["nombre"], "mhz": p["mhz"], "sitio": p["sitio"]}


def _push(subs: list[str], titulo: str, cuerpo: str, url: str, clave: str) -> int:
    from . import push
    try:
        with pool().connection() as con:
            eps = con.execute("SELECT endpoint FROM push_subs WHERE sub = ANY(%s)", [subs]).fetchall()
            return sum(push.encolar(con, x["endpoint"], titulo, cuerpo, url, clave=clave) for x in eps)
    except Exception as e:  # noqa: BLE001
        log.warning("No se pudo avisar (%s): %s", clave, e)
        return 0


def avisar(p: dict, aprobar: bool, nota: str | None) -> int:
    """Push a quien la propuso. Nunca hace fallar la revisión."""
    que = f"«{p['nombre']}» en {p['mhz']:g} MHz"
    return _push([p["sub"]], "Nombre de emisora " + ("aprobado" if aprobar else "rechazado"),
                 que + (" ya aparece al buscar la radio." if aprobar else " no se ha publicado.") + (f" {nota.strip()}" if nota and nota.strip() else ""),
                 "/#/radio/fm", f"nombre:{p['id']}")


def avisar_revisores(nombre: str, mhz: float, centro: str | None) -> int:
    subs = sorted(revisores())
    if not subs:
        return 0
    return _push(subs, "Nombre de emisora por revisar", f"«{nombre}» en {mhz:g} MHz" + (f" ({centro})" if centro else ""),
                 "/#/radio/fm", f"nombre-nuevo:{nombre}:{mhz}")


# ---------- API ----------
@router.post("/api/radiodifusion/nombres")
async def proponer(request: Request, p: NombreIn):
    """Propón qué radio es una FM que los datos oficiales no nombran: centro (sitio, de /api/radiodifusion/punto o /mapa) o punto
    (lat, lon: el centro más cercano que emite en esa frecuencia), frecuencia y nombre. Se publica al revisarlo."""
    sub = current(request)["sub"]
    return await asyncio.to_thread(crear, sub, p)


@router.get("/api/radiodifusion/nombres/mias")
async def mias(request: Request, desde: datetime | None = None):
    """Tus propuestas de nombres de emisora y su estado. Con `desde` (ISO 8601), solo las revisadas después. `revisor` dice si tu
    cuenta puede revisar las de los demás."""
    sub = current(request)["sub"]
    return {"propuestas": await asyncio.to_thread(de_persona, sub, desde), "revisor": es_revisor(sub)}


@router.get("/api/radiodifusion/nombres/revision")
async def revision_lista(request: Request):
    """Nombres de emisora pendientes de revisar (cuentas de revisión, MG_ADMIN_SUBS), con el nombre que tienen ahora."""
    _revisor(request)
    return {"propuestas": await asyncio.to_thread(pendientes)}


@router.post("/api/radiodifusion/nombres/revision/{pid}")
async def revision_resolver(request: Request, pid: int, r: Resolucion):
    """Aprueba (la emisora toma ese nombre y se avisa a quien lo propuso) o rechaza un nombre propuesto (cuentas de revisión)."""
    _revisor(request)
    return await asyncio.to_thread(resolver, pid, r.aprobar, r.nota)
