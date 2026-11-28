"""Ingestor APRS-IS (solo lectura). Uso: python -m meteoguilda.ingest

Variables: MG_APRS_HOST (rotate.aprs2.net), MG_APRS_PORT (14580),
MG_APRS_FILTER (por defecto: círculo de MG_APRS_RADIUS km alrededor de cada lugar).
"""
from __future__ import annotations

import logging
import os
import random
import socket
import time
from collections import deque

import psycopg
from psycopg_pool import PoolTimeout

from . import aprs_vivo, configuracion, db, store
from .aprs import parse_packet
from .places import PLACES
from .qc import range_ok

log = logging.getLogger("ingest")
HOST = os.environ.get("MG_APRS_HOST", "rotate.aprs2.net")
PORT = int(os.environ.get("MG_APRS_PORT", "14580"))
# Los filtros APRS-IS se combinan con OR: "t/w" traería TODOS los paquetes meteo del mundo.
# Por eso se pide solo un círculo por lugar (todo tipo de paquete) y se filtra el meteo localmente.
RADIUS_KM = int(os.environ.get("MG_APRS_RADIUS", "60"))


def filtro(valor: str | None) -> str:
    """Filtro APRS-IS a usar. Docker (`env_file`) deja los comentarios al final de la línea dentro del valor
    (`MG_APRS_FILTER=   # vacío = …` llegaba como filtro «# vacío = …» y el servidor no mandaba nada), así que se corta en el primer «#»."""
    limpio = (valor or "").split("#", 1)[0].strip()
    return limpio or " ".join(f"r/{p.lat:.3f}/{p.lon:.3f}/{RADIUS_KM}" for p in PLACES)


FILTER = filtro(os.environ.get("MG_APRS_FILTER"))


MAX_PENDIENTES = 5000          # observaciones guardadas en memoria mientras la base no responde (se descartan las más antiguas)
ESTABLE_S = 60                 # una conexión que dura menos que esto no reinicia la espera creciente (servidor que acepta y corta)


def espera_siguiente(actual: float, maximo: float = 300) -> float:
    """Siguiente espera entre reconexiones: el doble, con tope y un ±10 % de dispersión (para no sincronizarse con otros clientes)."""
    return min(actual * 2, maximo) * random.uniform(0.9, 1.1)


class Volcado:
    """Escribe en la base por lotes. Si la base no responde, guarda en memoria (con tope) y reintenta con espera creciente,
    sin tumbar el proceso ni escribir una línea de registro por paquete."""

    def __init__(self) -> None:
        self.wx: deque = deque(maxlen=MAX_PENDIENTES)
        self.pos: list[dict] = []
        self.ultimo = time.time()
        self.reintento_en = 0.0
        self.espera = 2.0
        self.caida_desde: float | None = None

    def añadir(self, wx=None, pos=None) -> None:
        if wx is not None:
            wx.recibido = time.time()          # hora real del paquete aunque se escriba más tarde (corte de la base)
            self.wx.append(wx)
        if pos is not None:
            self.pos.append(pos)
            if len(self.pos) > MAX_PENDIENTES:
                del self.pos[:len(self.pos) - MAX_PENDIENTES]

    def toca(self, now: float) -> bool:
        return bool(self.wx or self.pos) and now >= self.reintento_en and (len(self.wx) + len(self.pos) >= 50 or now - self.ultimo > 10)

    def volcar(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        try:
            if self.wx:
                try:
                    store.insert_many(list(self.wx))
                except (psycopg.DataError, psycopg.IntegrityError) as e:     # un dato que la base rechaza: se descarta el lote, no es un corte
                    log.warning("lote de %s observaciones descartado: %s", len(self.wx), type(e).__name__)
                self.wx.clear()
            if self.pos:
                try:
                    aprs_vivo.guardar(self.pos)
                except psycopg.DataError as e:      # un dato raro no debe tumbar la meteo ni reintentarse para siempre
                    log.warning("posiciones APRS descartadas: %s", e)
                self.pos = []
        except (psycopg.Error, PoolTimeout) as e:
            if self.caida_desde is None:
                self.caida_desde = now
                log.warning("la base no responde (%s); se guardan los paquetes en memoria y se reintenta", type(e).__name__)
            self.reintento_en = now + self.espera
            self.espera = min(self.espera * 2, 60)
            return False
        if self.caida_desde is not None:
            log.info("base recuperada tras %.0f s", now - self.caida_desde)
            self.caida_desde = None
        self.ultimo, self.reintento_en, self.espera = now, 0.0, 2.0
        return True


def run() -> None:
    for problema in configuracion.avisos():
        log.warning("configuración sospechosa: %s", problema)
    db.init_schema_con_reintentos()
    backoff = 5.0
    vol = Volcado()
    last_purge = time.time()
    while True:
        inicio = time.time()
        motivo = "el servidor cerró la conexión"
        try:
            with socket.create_connection((HOST, PORT), timeout=30) as s:
                s.settimeout(120)
                f = s.makefile("rw", encoding="utf-8", errors="replace", newline="\n")
                f.write(f"user N0CALL pass -1 vers meteoguilda 0.1 filter {FILTER}\r\n")
                f.flush()
                log.info("conectado a %s:%s", HOST, PORT)
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        o = parse_packet(line)
                        if o and o.lat is not None and range_ok(o):
                            vol.añadir(wx=o)
                        if p := aprs_vivo.parse_posicion(line):      # APRS en vivo: última posición de cada estación
                            vol.añadir(pos=p)
                    now = time.time()
                    if vol.toca(now):
                        vol.volcar(now)
                    if now - last_purge > 3600 and vol.caida_desde is None:
                        try:
                            store.purge()
                            aprs_vivo.purgar()
                        except (psycopg.Error, PoolTimeout) as e:
                            log.warning("purga APRS aplazada: %s", type(e).__name__)
                        last_purge = now
        except (OSError, TimeoutError) as e:
            motivo = f"conexión perdida ({e})"
        # Siempre se espera antes de reconectar (también si el servidor cierra sin error): nada de bucles calientes.
        if time.time() - inicio > ESTABLE_S:
            backoff = 5.0
        log.warning("%s; reintento en %.0f s", motivo, backoff)
        time.sleep(backoff)
        backoff = espera_siguiente(backoff)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run()
