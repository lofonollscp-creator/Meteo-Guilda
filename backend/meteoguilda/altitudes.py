"""Altitud del terreno (DEM de Open-Meteo, ~90 m) de puntos sueltos, con caché permanente en la base (`altitud_punto`, coordenadas a 3 decimales).
La usa la verificación para saber si una baliza APRS o un lugar están a una altura comparable. Nunca lanza: lo que no se sepa sale como None."""
from __future__ import annotations

import logging

import httpx

from . import openmeteo
from .db import pool

log = logging.getLogger("meteoguilda.altitudes")


def _k(lat: float, lon: float) -> tuple[float, float]:
    return round(lat, 3), round(lon, 3)


def guardadas(puntos: list[tuple[float, float]]) -> dict[tuple[float, float], float]:
    if not puntos:
        return {}
    ks = list({_k(*p) for p in puntos})
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT lat3, lon3, alt FROM altitud_punto WHERE (lat3, lon3) IN (SELECT * FROM unnest(%s::real[], %s::real[]))",
                                [[k[0] for k in ks], [k[1] for k in ks]]).fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning("altitudes (base): %s", e)
        return {}
    return {_k(f["lat3"], f["lon3"]): f["alt"] for f in filas}


async def de_puntos(http: httpx.AsyncClient | None, puntos: list[tuple[float, float]]) -> list[float | None]:
    """Altitud (m) de cada punto, de la caché o de Open-Meteo (lotes de 100). None si no se sabe."""
    hay = guardadas(puntos)
    faltan = sorted({_k(*p) for p in puntos} - set(hay))
    if faltan and http is not None:
        try:
            alts = await openmeteo.elevations(faltan, http)
            nuevas = [(k[0], k[1], float(a)) for k, a in zip(faltan, alts) if a is not None]
            with pool().connection() as con:
                for f in nuevas:
                    con.execute("INSERT INTO altitud_punto (lat3, lon3, alt) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", f)
            hay |= {(f[0], f[1]): f[2] for f in nuevas}
        except Exception as e:  # noqa: BLE001
            log.warning("altitudes (Open-Meteo): %s", e)
    return [hay.get(_k(*p)) for p in puntos]
