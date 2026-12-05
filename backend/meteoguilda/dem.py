"""Altitud del terreno SIN gastar cuota de Open-Meteo: mosaicos «Terrarium» de AWS Terrain Tiles (datos abiertos: SRTM, Copernicus/
EU-DEM y otros, sin clave ni límite de uso).

Por qué (5-dic-2026): las coberturas de repetidores y emisoras piden cientos de puntos de elevación por cálculo, y Open-Meteo los
cuenta en la misma cuota diaria que las previsiones; ese día se agotó y las previsiones pasaron a datos guardados hasta medianoche.

- Zoom 10: mosaicos de 256×256 px (≈ 115 m por píxel en España; un mosaico cubre ≈ 29 km). Altura = R·256 + G + B/256 − 32768.
- PNG RGB de 8 bits descodificado con la biblioteca estándar (zlib + filtros PNG), en un hilo aparte para no frenar el servidor.
- Caché en memoria de los últimos mosaicos (≈ 200 kB cada uno).
Lanza DEMNoDisponible si no puede leer algún mosaico: quien llama decide si recurrir a Open-Meteo."""
from __future__ import annotations

import asyncio
import math
import struct
import zlib
from collections import OrderedDict

import httpx

URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
ZOOM = 10
MAX_CACHE = 96
_cache: OrderedDict[tuple[int, int, int], bytes] = OrderedDict()
_cerrojos: dict[tuple[int, int, int], asyncio.Lock] = {}


class DEMNoDisponible(Exception):
    pass


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def png_rgb(data: bytes) -> tuple[int, int, int, bytes]:
    """PNG de 8 bits RGB o RGBA sin entrelazar → (ancho, alto, bytes por píxel, píxeles sin filtrar fila a fila)."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("no es PNG")
    i, idat, ihdr = 8, [], None
    while i < len(data):
        n, = struct.unpack(">I", data[i:i + 4])
        tipo, cuerpo = data[i + 4:i + 8], data[i + 8:i + 8 + n]
        if tipo == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", cuerpo)
        elif tipo == b"IDAT":
            idat.append(cuerpo)
        elif tipo == b"IEND":
            break
        i += 12 + n
    if not ihdr:
        raise ValueError("PNG sin cabecera")
    w, h, prof, color, _, _, entrel = ihdr
    if prof != 8 or color not in (2, 6) or entrel:
        raise ValueError("PNG no soportado")
    bpp = 3 if color == 2 else 4
    raw = zlib.decompress(b"".join(idat))
    fila = w * bpp
    out = bytearray(h * fila)
    prev = bytearray(fila)
    pos = 0
    for y in range(h):
        f = raw[pos]
        cur = bytearray(raw[pos + 1:pos + 1 + fila])
        pos += 1 + fila
        if f == 1:
            for x in range(bpp, fila):
                cur[x] = (cur[x] + cur[x - bpp]) & 255
        elif f == 2:
            for x in range(fila):
                cur[x] = (cur[x] + prev[x]) & 255
        elif f == 3:
            for x in range(fila):
                cur[x] = (cur[x] + ((cur[x - bpp] if x >= bpp else 0) + prev[x]) // 2) & 255
        elif f == 4:
            for x in range(fila):
                cur[x] = (cur[x] + _paeth(cur[x - bpp] if x >= bpp else 0, prev[x], prev[x - bpp] if x >= bpp else 0)) & 255
        elif f != 0:
            raise ValueError("filtro PNG desconocido")
        out[y * fila:(y + 1) * fila] = cur
        prev = cur
    return w, h, bpp, bytes(out)


def pixel(lat: float, lon: float, z: int = ZOOM) -> tuple[int, int, int, int]:
    """(x, y) del mosaico y (px, py) del píxel en Web Mercator."""
    n = 2 ** z
    lat = max(min(lat, 85.0511), -85.0511)
    fx = (lon + 180) / 360 * n
    fy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    x, y = int(fx), int(fy)
    return x % n, min(max(y, 0), n - 1), min(int((fx - x) * 256), 255), min(int((fy - y) * 256), 255)


def altura(rgb: bytes, px: int, py: int, bpp: int = 3) -> float:
    i = (py * 256 + px) * bpp
    return rgb[i] * 256 + rgb[i + 1] + rgb[i + 2] / 256 - 32768


async def _mosaico(http: httpx.AsyncClient, k: tuple[int, int, int]) -> tuple[bytes, int]:
    hit = _cache.get(k)
    if hit is not None:
        _cache.move_to_end(k)
        return hit
    lock = _cerrojos.setdefault(k, asyncio.Lock())
    async with lock:
        hit = _cache.get(k)
        if hit is not None:
            return hit
        try:
            r = await http.get(URL.format(z=k[0], x=k[1], y=k[2]), timeout=20)
            r.raise_for_status()
            w, h, bpp, px = await asyncio.to_thread(png_rgb, r.content)
            if (w, h) != (256, 256):
                raise ValueError("mosaico de tamaño inesperado")
        except Exception as e:  # noqa: BLE001
            raise DEMNoDisponible(f"mosaico {k}: {type(e).__name__} {e}") from e
        _cache[k] = (px, bpp)
        while len(_cache) > MAX_CACHE:
            _cache.popitem(last=False)
    _cerrojos.pop(k, None)
    return _cache[k]


async def elevaciones(points: list[tuple[float, float]], http: httpx.AsyncClient, z: int = ZOOM) -> list[float]:
    """Altitud (m) de cada punto. Lanza DEMNoDisponible si falla algún mosaico."""
    px = [pixel(la, lo, z) for la, lo in points]
    for k in dict.fromkeys((z, x, y) for x, y, _, _ in px):
        await _mosaico(http, k)
    out = []
    for x, y, i, j in px:
        rgb, bpp = _cache.get((z, x, y)) or await _mosaico(http, (z, x, y))
        out.append(round(max(altura(rgb, i, j, bpp), 0.0), 1))          # el mar, a 0 (no la batimetría)
    return out
