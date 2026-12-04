"""Reputación de las balizas meteorológicas APRS (dic-2026): detecta las que fallan de forma persistente, que el control espacial de cada
momento (qc.py) no ve porque una desviación de 3–4 °C no es «imposible».

Cada CADA_H horas, con las últimas VENTANA_H horas de observaciones:
- **congelada**: la temperatura no se ha movido en 24 h (sensor parado o datos repetidos);
- **al sol**: de día se pasa de caliente frente a sus vecinas (≥ UMBRAL_C) y de noche no (garita al sol, cerca de una pared);
- **desviada**: se aparta siempre de sus vecinas (≥ UMBRAL_C de mediana).
Las vecinas son las balizas a ≤ RADIO_KM con la temperatura llevada a la misma altitud (DEM, 6,5 °C/km). Hacen falta MIN_HORAS horas
comparables. Las marcadas quedan fuera de la verificación y de las observaciones cercanas (qc.quality_flags) hasta que se corrijan solas:
la reputación se recalcula cada vez. Nunca lanza."""
from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import defaultdict

from . import altitudes
from .db import pool
from .qc import haversine_km

log = logging.getLogger("meteoguilda.reputacion")
VENTANA_H = 72
CADA_H = 6
RADIO_KM = 30
UMBRAL_C = 3.0
MIN_HORAS = 20
MIN_VECINAS = 2
LAPSE = 6.5 / 1000
_malas: tuple[float, dict[str, str]] = (0.0, {})


def _horarias() -> list[dict]:
    with pool().connection() as con:
        return con.execute(
            "SELECT callsign, date_trunc('hour', ts) AS h, avg(temp_c) AS t, avg(ST_Y(geom::geometry)) AS lat, avg(ST_X(geom::geometry)) AS lon "
            "FROM obs WHERE ts > now() - make_interval(hours => %s) AND temp_c IS NOT NULL GROUP BY 1, 2", [VENTANA_H]).fetchall()


def evaluar(filas: list[dict], alts: dict[str, float | None], hora_local=lambda h: (h.hour + 1) % 24) -> dict[str, dict]:
    """callsign → {estado, sesgo_c, sesgo_dia_c, sesgo_noche_c, horas}. `alts`: altitud de cada baliza (None si no se sabe)."""
    por_hora: dict = defaultdict(dict)
    pos: dict[str, tuple[float, float]] = {}
    serie: dict[str, list[float]] = defaultdict(list)
    for f in filas:
        por_hora[f["h"]][f["callsign"]] = f["t"]
        pos[f["callsign"]] = (f["lat"], f["lon"])
        serie[f["callsign"]].append(f["t"])
    vecinas = {c: [o for o in pos if o != c and haversine_km(*pos[c], *pos[o]) <= RADIO_KM] for c in pos}
    reducir = lambda c, t: t + (alts.get(c) or 0) * LAPSE if alts.get(c) is not None else t  # noqa: E731  (a nivel del mar, para comparar)
    out = {}
    for c in pos:
        dif_dia, dif_noche = [], []
        for h, vals in por_hora.items():
            if c not in vals:
                continue
            vs = [reducir(o, vals[o]) for o in vecinas[c] if o in vals and (alts.get(o) is not None) == (alts.get(c) is not None)]
            if len(vs) < MIN_VECINAS:
                continue
            d = reducir(c, vals[c]) - statistics.median(vs)
            (dif_dia if 10 <= hora_local(h) <= 17 else dif_noche).append(d)
        estado = "ok"
        r: dict = {"horas": len(dif_dia) + len(dif_noche)}
        quietas = serie[c][-24:]
        if len(quietas) >= 12 and statistics.pstdev(quietas) < 0.05:
            estado = "congelada"
        if r["horas"] >= MIN_HORAS:
            todas = dif_dia + dif_noche
            r["sesgo_c"] = round(statistics.median(todas), 1)
            r["sesgo_dia_c"] = round(statistics.median(dif_dia), 1) if len(dif_dia) >= 5 else None
            r["sesgo_noche_c"] = round(statistics.median(dif_noche), 1) if len(dif_noche) >= 5 else None
            if estado == "ok":
                if abs(r["sesgo_c"]) >= UMBRAL_C:
                    estado = "desviada"
                elif (r["sesgo_dia_c"] or 0) >= UMBRAL_C and abs(r["sesgo_noche_c"] or 0) < UMBRAL_C / 2:
                    estado = "al_sol"
        r["estado"] = estado
        out[c] = r
    return out


async def actualizar(http) -> dict[str, int]:
    """Recalcula y guarda la reputación de todas las balizas con datos recientes. Devuelve el recuento por estado."""
    try:
        filas = await asyncio.to_thread(_horarias)
        pos = {}
        for f in filas:
            pos[f["callsign"]] = (f["lat"], f["lon"])
        calls = list(pos)
        vals = await altitudes.de_puntos(http, [pos[c] for c in calls])
        res = evaluar(filas, dict(zip(calls, vals)))
        with pool().connection() as con:
            for c, r in res.items():
                con.execute("INSERT INTO aprs_reputacion (callsign, estado, sesgo_c, sesgo_dia_c, sesgo_noche_c, horas, actualizada) "
                            "VALUES (%s,%s,%s,%s,%s,%s, now()) ON CONFLICT (callsign) DO UPDATE SET estado = EXCLUDED.estado, sesgo_c = EXCLUDED.sesgo_c, "
                            "sesgo_dia_c = EXCLUDED.sesgo_dia_c, sesgo_noche_c = EXCLUDED.sesgo_noche_c, horas = EXCLUDED.horas, actualizada = now()",
                            [c, r["estado"], r.get("sesgo_c"), r.get("sesgo_dia_c"), r.get("sesgo_noche_c"), r["horas"]])
            con.execute("DELETE FROM aprs_reputacion WHERE actualizada < now() - interval '7 days'")
        global _malas
        _malas = (0.0, {})
        cuenta: dict[str, int] = defaultdict(int)
        for r in res.values():
            cuenta[r["estado"]] += 1
        log.info("reputación APRS: %s", dict(cuenta))
        return dict(cuenta)
    except Exception as e:  # noqa: BLE001
        log.warning("reputación APRS: %s %s", type(e).__name__, e)
        return {}


def malas() -> dict[str, str]:
    """callsign → estado de las balizas que no se usan (caché de 10 min; sin base, ninguna)."""
    global _malas
    if time.time() - _malas[0] < 600:
        return _malas[1]
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT callsign, estado FROM aprs_reputacion WHERE estado <> 'ok'").fetchall()
        _malas = (time.time(), {f["callsign"]: f["estado"] for f in filas})
    except Exception:  # noqa: BLE001
        _malas = (time.time(), {})
    return _malas[1]


async def bucle(http) -> None:
    while True:
        await actualizar(http)
        await asyncio.sleep(CADA_H * 3600)
