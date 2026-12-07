"""Turno común para las llamadas a AEMET OpenData.

La misma clave sirve avisos, observaciones, previsión municipal y aludes, y AEMET limita las peticiones por minuto a la clave entera:
antes cada módulo llevaba su propia pausa y, cuando uno recibía un 429, los demás seguían llamando y alargaban el castigo.
Aquí hay una sola cola (como mucho una petición cada INTERVALO_S) y una sola pausa tras un 429, que respeta `Retry-After`
y crece si AEMET sigue limitando. Mientras dura, cada módulo sirve lo último que tenga guardado.
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

log = logging.getLogger("meteoguilda.aemet_limite")
INTERVALO_S = 1.5            # ≤ 40 peticiones por minuto (AEMET corta hacia las 50)
ESPERA_S = 300               # pausa tras un 429 sin Retry-After; se dobla con cada 429 seguido (máx. 1 h)
ESPERA_MAX_S = 3600


class Frenado(Exception):
    """AEMET está limitando: no se llama hasta `hasta` (epoch)."""

    def __init__(self, hasta: float):
        super().__init__(f"AEMET limitada hasta {time.strftime('%H:%M UTC', time.gmtime(hasta))}")
        self.hasta = hasta


_estado = {"frenado_hasta": 0.0, "seguidos": 0, "ult_429": 0.0, "n_429": 0, "llamadas": 0, "ult_ok": 0.0}
_siguiente = 0.0
_lock: asyncio.Lock | None = None


def frenado() -> bool:
    return time.time() < _estado["frenado_hasta"]


async def turno() -> None:
    """Espera su hueco en la cola común. Lanza Frenado si AEMET está limitando (no se espera: se sirve lo guardado)."""
    global _siguiente, _lock
    if frenado():
        raise Frenado(_estado["frenado_hasta"])
    if _lock is None:
        _lock = asyncio.Lock()
    async with _lock:
        espera = _siguiente - time.time()
        if espera > 0:
            await asyncio.sleep(espera)
        if frenado():
            raise Frenado(_estado["frenado_hasta"])
        _siguiente = time.time() + INTERVALO_S
        _estado["llamadas"] += 1


def limitar(r: httpx.Response | None = None) -> float:
    """Anota un 429 (o 503 por límite): pausa común según Retry-After o creciente. Devuelve los segundos de pausa."""
    _estado["seguidos"] += 1
    espera = min(ESPERA_MAX_S, ESPERA_S * 2 ** (_estado["seguidos"] - 1))
    ra = r.headers.get("retry-after") if r is not None else None
    if ra:
        try:
            espera = max(60, min(ESPERA_MAX_S, int(float(ra))))
        except ValueError:
            pass
    ahora = time.time()
    _estado.update(frenado_hasta=max(_estado["frenado_hasta"], ahora + espera), ult_429=ahora, n_429=_estado["n_429"] + 1)
    log.info("AEMET limita (429): pausa común de %d s", espera)
    return espera


def bien() -> None:
    _estado["seguidos"] = 0
    _estado["ult_ok"] = time.time()


async def get(http: httpx.AsyncClient, url: str, **kw) -> httpx.Response:
    """GET a la API de AEMET (primer paso) por la cola común. 429 → pausa común y Frenado; otros errores, raise_for_status."""
    await turno()
    r = await http.get(url, **kw)
    if getattr(r, "status_code", 200) == 429:          # (los dobles de las pruebas no siempre traen status_code)
        limitar(r)
        raise Frenado(_estado["frenado_hasta"])
    r.raise_for_status()
    bien()
    return r


def estado() -> dict:
    ahora = time.time()
    return {"limitada": frenado(), "hasta": _estado["frenado_hasta"] if frenado() else None,
            "espera_s": max(0, int(_estado["frenado_hasta"] - ahora)),
            "ultimo_429_hace_s": int(ahora - _estado["ult_429"]) if _estado["ult_429"] else None, "limites_429": _estado["n_429"],
            "ultima_respuesta_ok_hace_s": int(ahora - _estado["ult_ok"]) if _estado["ult_ok"] else None,
            "peticiones": _estado["llamadas"], "intervalo_s": INTERVALO_S}
