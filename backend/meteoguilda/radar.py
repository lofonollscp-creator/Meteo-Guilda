"""Radar de precipitación (RainViewer, uso personal y no comercial; atribución obligatoria) a través del propio servidor (dic-2026).

El navegador no habla con RainViewer: pide aquí la lista de imágenes (las de las 2 últimas horas, cada 10 min) y las teselas, que se
validan (solo imágenes vigentes y zoom ≤ 7, el máximo del plan gratuito; MapLibre amplía a partir de ahí) y se guardan en memoria.
Así la CSP no cambia, la IP de quien mira el mapa no sale a terceros y se cachea como pide RainViewer. Nunca lanza: si la fuente
falla, tesela transparente."""
from __future__ import annotations

import logging
import struct
import time
import zlib
from collections import OrderedDict

import httpx

log = logging.getLogger("meteoguilda.radar")
LISTA = "https://api.rainviewer.com/public/weather-maps.json"
ZOOM_MAX = 7
COLOR = 2                  # «Universal Blue»
OPCIONES = "1_1"           # suavizado y nieve en otro color
TTL_LISTA = 300
MAX_TESELAS = 3000
_lista: tuple[float, dict] = (0.0, {})
_teselas: OrderedDict[tuple, bytes] = OrderedDict()


def _png_vacio(n: int = 256) -> bytes:
    fila = b"\x00" + b"\x00" * (4 * n)
    def trozo(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + trozo(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + trozo(b"IDAT", zlib.compress(fila * n, 9)) + trozo(b"IEND", b""))


VACIO = _png_vacio()


async def imagenes(http: httpx.AsyncClient) -> dict:
    """{"frames": [{"t": epoch, "path": ...}], "host": ...} de las últimas 2 h (caché de 5 min)."""
    global _lista
    if _lista[1] and time.time() - _lista[0] < TTL_LISTA:
        return _lista[1]
    try:
        r = await http.get(LISTA, timeout=10)
        r.raise_for_status()
        d = r.json()
        frames = [{"t": int(f["time"]), "path": f["path"]} for f in (d.get("radar") or {}).get("past", []) if f.get("path", "").startswith("/v2/radar/")]
        _lista = (time.time(), {"host": d.get("host", "https://tilecache.rainviewer.com"), "frames": frames})
    except Exception as e:  # noqa: BLE001
        log.warning("radar: lista %s %s", type(e).__name__, e)
    return _lista[1] or {"host": "", "frames": []}


async def tesela(http: httpx.AsyncClient, t: int, z: int, x: int, y: int) -> tuple[bytes, bool]:
    """(PNG, encontrada). Imagen desconocida o fuera de rango → transparente."""
    if not (0 <= z <= ZOOM_MAX and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return VACIO, False
    k = (t, z, x, y)
    if k in _teselas:
        _teselas.move_to_end(k)
        return _teselas[k], True
    lst = await imagenes(http)
    f = next((f for f in lst["frames"] if f["t"] == t), None)
    if not f:
        return VACIO, False
    try:
        r = await http.get(f"{lst['host']}{f['path']}/256/{z}/{x}/{y}/{COLOR}/{OPCIONES}.png", timeout=10)
        r.raise_for_status()
        png = r.content if r.content[:8] == b"\x89PNG\r\n\x1a\n" else VACIO
    except Exception as e:  # noqa: BLE001
        log.warning("radar: tesela %s %s", type(e).__name__, e)
        return VACIO, False
    _teselas[k] = png
    while len(_teselas) > MAX_TESELAS:
        _teselas.popitem(last=False)
    return png, True
