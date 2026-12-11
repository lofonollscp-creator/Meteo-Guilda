"""Inicio en un solo viaje (fase 1 de rendimiento).

La app pedía al abrir unas 38 consultas: ajustes, lugares, previsión y lectura de IA de casa y de cada favorito, 6 actividades dos
veces, astro, avisos, mar, precisión… POST /api/inicio las hace dentro del servidor a la vez y devuelve cada respuesta tal cual la daría
su ruta (la app las lee con el mismo código). Una sección que falla no tumba las demás: sale en `errores`.

Las llamadas internas pasan por la misma API (sesión, límites por IP y cachés), así que no hay lógica duplicada.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

router = APIRouter()

ACTIVIDADES = ("senderismo", "ciclismo", "dron", "colada", "estrellas", "playa")
DETALLE = {"astro": "/api/astro", "avisos": "/api/avisos", "mar": "/api/mar", "precision": "/api/precision"}


class Punto(BaseModel):
    """Un lugar como lo pide la app: `place` (id de los principales) o lat+lon (+ nombre)."""
    id: str = Field(max_length=80)                       # clave con la que la app lo reconoce en la respuesta
    place: str | None = Field(None, max_length=40)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    name: str | None = Field(None, max_length=80)


class InicioReq(BaseModel):
    casa: Punto | None = None
    lugares: list[Punto] = Field(default_factory=list, max_length=12)      # favoritos y lugares con alertas
    ajustes: bool = True                    # /api/me/settings y /api/places
    detalle: bool = True                    # astro, avisos, mar y precisión de casa
    actividades: list[str] = Field(default_factory=lambda: list(ACTIVIDADES), max_length=8)
    ia: bool = True                         # lectura de IA ya generada (nunca gasta tokens)
    aire: bool = True                       # /api/air de casa y de cada lugar con lat+lon
    refrescar: bool = False                 # refresh=1 en la previsión de casa
    ahora: bool = True                      # /api/ahora de casa: tiempo de este momento ajustado a las estaciones y lluvia cada 15 min


CASAS_MAX = 20
CUOTA_CASAS_PCT = 60          # por encima de este % de la cuota diaria de Open-Meteo no se precalienta nada


def casas_activas(limite: int = CASAS_MAX) -> list[tuple[float, float]]:
    """Ubicaciones «casa» de las cuentas con sesión abierta (las que abrirán la app pronto), sin repetir punto."""
    from .db import pool
    with pool().connection() as con:
        filas = con.execute("""SELECT DISTINCT (s.settings->'home'->>'lat')::float AS lat, (s.settings->'home'->>'lon')::float AS lon
                               FROM user_settings s JOIN web_sessions w ON w.sub = s.sub
                               WHERE w.expires_at > now() AND s.settings ? 'home' AND jsonb_typeof(s.settings->'home') = 'object'
                               LIMIT %s""", [limite]).fetchall()
    return [(f["lat"], f["lon"]) for f in filas if f["lat"] is not None and f["lon"] is not None]


def puede_precalentar(cuota_estado: dict) -> bool:
    return not cuota_estado.get("frenado") and (cuota_estado.get("porcentaje") or {}).get("dia", 0) < CUOTA_CASAS_PCT


def cliente(app, request: Request) -> httpx.AsyncClient:
    """Cliente para llamar a la propia API en nombre de quien pide (su cookie, su IP para los límites)."""
    h = {k: v for k, v in {"cookie": request.headers.get("cookie"), "x-forwarded-for": request.headers.get("x-forwarded-for"),
                           "accept": "application/json", "accept-language": request.headers.get("accept-language"),
                           "x-admin-token": request.headers.get("x-admin-token"), "x-act-as": request.headers.get("x-act-as")}.items() if v}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(request.client.host if request.client else "127.0.0.1", 0)),
                             base_url="http://interno", timeout=60, headers=h)


def lector(c: httpx.AsyncClient):
    """GET que devuelve el JSON o lanza RuntimeError «código: motivo» (para juntar varias respuestas y apuntar las que fallan)."""
    async def get(path: str, params: dict | None = None):
        r = await c.get(path, params={k: v for k, v in (params or {}).items() if v is not None})
        if r.status_code >= 400:
            try:
                det = r.json().get("detail", r.text)
            except ValueError:
                det = r.text
            raise RuntimeError(f"{r.status_code}: {str(det)[:160]}")
        return r.json()
    return get


def _q(p: Punto) -> dict:
    if p.place:
        return {"place": p.place}
    q: dict[str, Any] = {"lat": p.lat, "lon": p.lon}
    if p.name:
        q["name"] = p.name
    return q


def _coords(p: Punto) -> dict | None:
    return {"lat": p.lat, "lon": p.lon} if p.lat is not None and p.lon is not None else None


async def componer(app, request: Request, req: InicioReq) -> dict:
    t0 = time.perf_counter()
    tareas: dict[str, Any] = {}
    async with cliente(app, request) as c:
        get = lector(c)

        if req.ajustes:
            tareas["ajustes"] = get("/api/me/settings")
            tareas["lugares"] = get("/api/places")
        if req.casa:
            q = _q(req.casa) | ({"refresh": "1"} if req.refrescar else {})
            tareas["casa.prevision"] = get("/api/forecast", q)
            if req.ia:
                tareas["casa.ia"] = get("/api/forecast/ai", {k: v for k, v in _q(req.casa).items() if k != "name"} | {"solo_cache": "1"})
            if req.ahora:
                tareas["casa.ahora"] = get("/api/ahora", {k: v for k, v in _q(req.casa).items() if k != "name"})
            co = _coords(req.casa)
            if co and req.aire:
                tareas["casa.aire"] = get("/api/air", co)
            if co:
                if req.detalle:
                    for k, path in DETALLE.items():
                        tareas[f"casa.{k}"] = get(path, co)
                for a in req.actividades:
                    if a in ACTIVIDADES:
                        tareas[f"casa.actividad.{a}"] = get("/api/activity", {"activity": a, **co})
        for p in req.lugares:
            tareas[f"lugar.{p.id}.prevision"] = get("/api/forecast", _q(p))
            if req.ia:
                tareas[f"lugar.{p.id}.ia"] = get("/api/forecast/ai", {k: v for k, v in _q(p).items() if k != "name"} | {"solo_cache": "1"})
            if req.aire and _coords(p):
                tareas[f"lugar.{p.id}.aire"] = get("/api/air", _coords(p))
        claves = list(tareas)
        res = await asyncio.gather(*tareas.values(), return_exceptions=True)

    out: dict[str, Any] = {"casa": {"actividades": {}}, "lugares": {}, "errores": {}}
    for k, v in zip(claves, res):
        if isinstance(v, BaseException):
            out["errores"][k] = str(v) or type(v).__name__
            continue
        partes = k.split(".")
        if partes[0] in ("ajustes", "lugares") and len(partes) == 1:
            out[partes[0] if partes[0] == "ajustes" else "mis_lugares"] = v
        elif partes[0] == "casa" and partes[1] == "actividad":
            out["casa"]["actividades"][partes[2]] = v
        elif partes[0] == "casa":
            out["casa"][partes[1]] = v
        else:                                           # lugar.<id>.<seccion>; el id puede llevar puntos
            pid, sec = ".".join(partes[1:-1]), partes[-1]
            out["lugares"].setdefault(pid, {})[sec] = v
    out["consultas"] = len(claves)
    out["ms"] = round((time.perf_counter() - t0) * 1000)
    return out


@router.post("/api/inicio")
async def inicio(request: Request, req: InicioReq):
    """Todo lo que necesita la pantalla Hoy en un viaje: ajustes y lugares, previsión + lectura de IA ya hecha + «ahora» + astro, avisos, mar,
    precisión y actividades de casa, y previsión + IA de cada lugar de `lugares` (≤12). Cada sección es la respuesta de su ruta;
    las que fallan van a `errores` con su motivo."""
    return await componer(request.app, request, req)
