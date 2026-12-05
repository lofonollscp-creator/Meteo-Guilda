"""Altitud desde mosaicos Terrarium (dem.py) sin gastar cuota de Open-Meteo, y caída a Open-Meteo si no hay mosaico."""
import struct
import zlib

import httpx
import pytest

from meteoguilda import dem, openmeteo


def _png(alturas, filtro):
    """PNG RGB 256×256 Terrarium con la altura dada por (x, y), filas con el filtro indicado (0-4)."""
    filas, prev = [], bytes(768)
    for y in range(256):
        cur = bytearray()
        for x in range(256):
            v = alturas(x, y) + 32768
            cur += bytes([int(v // 256), int(v % 256), int((v % 1) * 256)])
        f = filtro(y)
        enc = bytearray()
        for i in range(768):
            a = cur[i - 3] if i >= 3 else 0
            b, c = prev[i], prev[i - 3] if i >= 3 else 0
            pred = (0, a, b, (a + b) // 2, dem._paeth(a, b, c))[f]
            enc.append((cur[i] - pred) & 255)
        filas.append(bytes([f]) + bytes(enc))
        prev = bytes(cur)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 256, 256, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(filas))) + chunk(b"IEND", b""))


def test_png_todos_los_filtros():
    w, h, bpp, px = dem.png_rgb(_png(lambda x, y: x * 3 + y * 2 - 100, lambda y: y % 5))
    assert (w, h, bpp) == (256, 256, 3)
    for x, y in ((0, 0), (5, 7), (255, 255), (128, 33)):
        assert dem.altura(px, x, y) == x * 3 + y * 2 - 100
    with pytest.raises(ValueError):
        dem.png_rgb(b"no")


def test_pixel():
    x, y, px, py = dem.pixel(0.0, 0.0, 1)
    assert (x, y, px, py) == (1, 1, 0, 0)
    x, y, _, _ = dem.pixel(41.39, 2.17, 10)
    assert (x, y) == (518, 382)


async def test_elevaciones_y_caida(monkeypatch):
    dem._cache.clear()
    png = _png(lambda x, y: 1000 + x, lambda y: 4)
    vistas = []

    def responder(req):
        vistas.append(req.url.host)
        if "elevation-tiles" in str(req.url):
            return httpx.Response(200, content=png)
        return httpx.Response(200, json={"elevation": [5.0, 6.0]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as h:
        e = await openmeteo.elevations([(41.39, 2.17), (41.391, 2.171)], h)
        assert all(1000 <= v <= 1255 for v in e) and all("open-meteo" not in v for v in vistas)
        n = len(vistas)
        await dem.elevaciones([(41.39, 2.17)], h)
        assert len(vistas) == n                           # de la caché

    def roto(req):
        if "elevation-tiles" in str(req.url):
            return httpx.Response(503)
        return httpx.Response(200, json={"elevation": [5.0, 6.0]})
    dem._cache.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(roto)) as h:
        assert await openmeteo.elevations([(41.39, 2.17), (40.0, -3.0)], h) == [5.0, 6.0]
    dem._cache.clear()
