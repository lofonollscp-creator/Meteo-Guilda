"""Cambios en tus radios favoritas (paquete P4).

Cuando los datos de radio cambian — emisores nuevos o dados de baja en la Arcom (parches mensuales de radio_actualizacion) o un
nombre de emisora de la comunidad aprobado (radio_nombres) — se avisa por push a quien tenga esa radio (favorito «radio», por su
nombre) o ese centro emisor (favorito «emisora») en favoritos, y se pueden consultar los cambios recientes que le afectan.
"""
from __future__ import annotations

import asyncio
import logging
import zlib
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Query, Request

from . import radiodifusion as rd
from .account import current
from .db import pool

router = APIRouter()
log = logging.getLogger("meteoguilda.radio_cambios")
MAX_EN_PUSH = 3


def _frase(c: dict) -> str:
    que = f"{c['mhz']:g} MHz" if c.get("mhz") else (f"DAB+ {c['bloque']}" if c.get("bloque") else "")
    donde = f" ({c['sitio']})" if c.get("sitio") else ""
    signo = {"alta": "+", "baja": "−", "nombre": "✎"}.get(c["tipo"], "·")
    return f"{signo} {c.get('radio') or '?'} {que}{donde}".replace("  ", " ")


def de_parche(accion: str, e: dict, fecha=None) -> dict:
    sid = f"fr:{e['lat']:.3f},{e['lon']:.3f}" if e.get("lat") is not None and e.get("lon") is not None else None
    return {"tipo": accion, "radio": e.get("radio"), "mhz": e.get("mhz"), "bloque": e.get("bloque"), "dab": bool(e.get("dab")),
            "sitio": _bonito(e.get("sitio")), "sitio_id": sid, "pais": "FR", "fecha": fecha.isoformat() if fecha else None}


def de_nombre(sitio_id: str, mhz: float, nombre: str, fecha=None) -> dict:
    s = rd._por_id().get(sitio_id) or {}
    return {"tipo": "nombre", "radio": nombre, "mhz": mhz, "bloque": None, "dab": False, "sitio": s.get("nombre"), "sitio_id": sitio_id,
            "pais": s.get("pais"), "fecha": fecha.isoformat() if fecha else None}


def _bonito(n: str | None) -> str | None:
    try:
        from .radio_actualizacion import bonito
        return bonito(n) if n else None
    except Exception:  # noqa: BLE001
        return n


def afecta(fav: dict, c: dict) -> bool:
    """¿Este cambio toca a este favorito? Radio: mismo nombre (sin acentos ni signos, o un alias); centro emisor: mismo id."""
    if fav["tipo"] == "radio":
        k = rd._clave(fav["ref"])
        kc = rd._clave(c.get("radio"))
        return bool(k) and (k == kc or rd.ALIAS.get(kc) == k or rd.ALIAS.get(k) == kc)
    if fav["tipo"] == "emisora":
        return bool(c.get("sitio_id")) and fav["ref"] == c["sitio_id"]
    return False


def recientes(desde: datetime) -> list[dict]:
    with pool().connection() as con:
        par = con.execute("SELECT accion, emisor, detectado FROM radiodifusion_parches WHERE detectado > %s ORDER BY id", [desde]).fetchall()
        nom = con.execute("SELECT sitio, mhz, nombre, revisado FROM radio_nombres WHERE estado = 'aprobada' AND revisado > %s ORDER BY revisado",
                          [desde]).fetchall()
    out = [de_parche(p["accion"], p["emisor"], p["detectado"]) for p in par] + [de_nombre(n["sitio"], n["mhz"], n["nombre"], n["revisado"]) for n in nom]
    return sorted(out, key=lambda c: c["fecha"] or "", reverse=True)


def para_persona(sub: str, desde: datetime) -> list[dict]:
    with pool().connection() as con:
        favs = con.execute("SELECT id, tipo, ref, nombre FROM radio_favoritos WHERE sub = %s AND tipo IN ('radio', 'emisora')", [sub]).fetchall()
    if not favs:
        return []
    out = []
    for c in recientes(desde):
        f = next((f for f in favs if afecta(f, c)), None)
        if f:
            out.append({**c, "favorito": {"id": f["id"], "tipo": f["tipo"], "ref": f["ref"], "nombre": f["nombre"]}, "frase": _frase(c)})
    return out


def avisar(cambios: list[dict]) -> int:
    """Push a cada persona con algún favorito afectado (uno por persona con los primeros cambios). Nunca lanza."""
    if not cambios:
        return 0
    try:
        with pool().connection() as con:
            favs = con.execute("SELECT sub, tipo, ref FROM radio_favoritos WHERE tipo IN ('radio', 'emisora')").fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning("favoritos para avisar: %s", e)
        return 0
    por_sub: dict[str, list[dict]] = {}
    for c in cambios:
        for sub in {f["sub"] for f in favs if afecta(f, c)}:
            por_sub.setdefault(sub, []).append(c)
    from .radio_nombres import _push
    hoy = datetime.now(timezone.utc).strftime("%Y%m%d")
    n = 0
    for sub, cs in por_sub.items():
        cuerpo = "; ".join(_frase(c) for c in cs[:MAX_EN_PUSH]) + (f" y {len(cs) - MAX_EN_PUSH} más" if len(cs) > MAX_EN_PUSH else "")
        n += _push([sub], "Cambios en tus radios favoritas", cuerpo, "/#/radio/fm", f"radiocambio:{hoy}:{zlib.crc32((sub + cuerpo).encode())}")
    if por_sub:
        log.info("cambios de radio: %d personas avisadas", len(por_sub))
    return n


@router.get("/api/radio/favoritos/cambios")
async def cambios(request: Request, dias: int = Query(90, ge=1, le=400), desde: datetime | None = Query(None)):
    """Cambios recientes que afectan a tus radios y centros emisores favoritos: emisores nuevos o dados de baja (Arcom, Francia) y nombres de
    emisora aprobados. Con `desde` (ISO), solo los posteriores (para avisar en la app)."""
    sub = current(request)["sub"]
    d = desde or (datetime.now(timezone.utc) - timedelta(days=dias))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    lista = await asyncio.to_thread(para_persona, sub, d)
    return {"cambios": lista, "desde": d.isoformat(timespec="seconds"), "total": len(lista)}
