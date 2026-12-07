"""Paquete sin conexión de una zona (fase 4): para salidas sin cobertura.

POST /api/paquete-zona junta en una respuesta lo que hace falta allí sin red: previsión de los próximos días, avisos, salida y puesta
de sol, mar si es costa, parte de montaña si se da altitud, repetidores en `radio_km`, emisoras FM y bloques DAB+ que llegan. La app
lo guarda en el iPhone y lo enseña sin conexión. Cada sección es la respuesta de su ruta; las que fallan van a `errores`.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from .inicio import cliente, lector

router = APIRouter()
MAX_REPETIDORES = 60


class PaqueteReq(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)
    radio_km: float = Field(30, ge=5, le=80)              # repetidores en este radio
    altitud: float | None = Field(None, ge=0, le=9000)     # con ella, parte de montaña en la cumbre
    montana: bool = False                                  # parte de montaña aunque no se dé altitud (la del terreno)


CAMPOS_REP = ("id", "callsign", "name", "freq_mhz", "shift_khz", "tone_hz", "mode", "band", "network", "color_code", "city", "lat", "lon",
              "covers_point")


def repetidores_ligeros(lista: Any) -> list[dict]:
    """Lo justo para sintonizar sin conexión (sin polígonos de cobertura), ordenados por distancia."""
    out = []
    for r in lista or []:
        if not isinstance(r, dict):
            continue
        x = {k: r[k] for k in CAMPOS_REP if r.get(k) is not None}
        if r.get("dist_km") is not None:
            x["dist_km"] = round(float(r["dist_km"]), 1)
        out.append(x)
    out.sort(key=lambda x: x.get("dist_km", 1e9))
    return out[:MAX_REPETIDORES]


async def componer(app, request: Request, req: PaqueteReq) -> dict:
    t0 = time.perf_counter()
    co = {"lat": req.lat, "lon": req.lon}
    async with cliente(app, request) as c:
        get = lector(c)
        tareas: dict[str, Any] = {
            "prevision": get("/api/forecast", co | ({"name": req.nombre} if req.nombre else {})),
            "avisos": get("/api/avisos", co),
            "astro": get("/api/astro", co),
            "mar": get("/api/mar", co),
            "repetidores": get("/api/repeaters/near", co | {"km": req.radio_km, "limit": MAX_REPETIDORES}),
            "fm": get("/api/radiodifusion/punto", co),
            "dab": get("/api/radiodifusion/dab", co),
        }
        if req.altitud is not None or req.montana:
            tareas["montana"] = get("/api/montana", co | ({"altitud": req.altitud} if req.altitud is not None else {}))
        claves = list(tareas)
        res = await asyncio.gather(*tareas.values(), return_exceptions=True)
    out: dict[str, Any] = {"lugar": {"lat": req.lat, "lon": req.lon, "nombre": req.nombre, "radio_km": req.radio_km},
                           "creado": datetime.now(timezone.utc).isoformat(timespec="minutes"), "errores": {}}
    for k, v in zip(claves, res):
        if isinstance(v, BaseException):
            out["errores"][k] = str(v) or type(v).__name__
        elif k == "repetidores":
            out[k] = repetidores_ligeros(v)
        else:
            out[k] = v
    out["ms"] = round((time.perf_counter() - t0) * 1000)
    out["resumen"] = resumen(out)
    return out


def resumen(p: dict) -> str:
    """Una frase de lo que lleva el paquete (para la lista de paquetes guardados y el asistente)."""
    partes = []
    pr = ((p.get("prevision") or {}).get("pronostico") or {}).get("resumen")
    if pr:
        partes.append(pr.split(". ")[0].rstrip(".") + ".")
    n_av = len([a for a in ((p.get("avisos") or {}).get("avisos") or []) if (a.get("severidad") or "").lower() != "minor"])
    if n_av:
        partes.append(f"{n_av} aviso{'s' if n_av > 1 else ''} oficial{'es' if n_av > 1 else ''}.")
    reps = p.get("repetidores") or []
    if reps:
        partes.append(f"{len(reps)} repetidores (el más cercano, {reps[0].get('callsign') or reps[0].get('name') or '?'} "
                      f"a {reps[0]['dist_km']:g} km).")
    fm = (p.get("fm") or {}).get("frecuencias") or []
    if fm:
        partes.append(f"{len(fm)} frecuencias de FM.")
    return " ".join(partes) or "Paquete sin datos: revisa los errores."


@router.post("/api/paquete-zona")
async def paquete_zona(request: Request, req: PaqueteReq):
    """Paquete sin conexión de una zona: previsión, avisos, sol, mar, montaña (con altitud), repetidores en radio_km, FM y DAB+ que llegan.
    Pensado para guardarlo en el móvil antes de ir a un sitio sin cobertura. Los fallos van a `errores`."""
    return await componer(request.app, request, req)
