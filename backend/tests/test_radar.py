"""Radar a través del servidor: lista de imágenes, validación de teselas y caché."""
import httpx
import pytest

from meteoguilda import radar


@pytest.fixture(autouse=True)
def _limpia():
    radar._lista = (0.0, {}); radar._teselas.clear()


def _cli(log):
    def h(req: httpx.Request):
        log.append(str(req.url))
        if req.url.host == "api.rainviewer.com":
            return httpx.Response(200, json={"host": "https://tilecache.rainviewer.com", "radar": {"past": [{"time": 100, "path": "/v2/radar/abc"},
                                                                                                         {"time": 700, "path": "/v2/radar/def"}]}})
        return httpx.Response(200, content=b"\x89PNG\r\n\x1a\nDATOS")
    return httpx.AsyncClient(transport=httpx.MockTransport(h))


async def test_lista_y_teselas_con_cache():
    log = []
    async with _cli(log) as c:
        assert [f["t"] for f in (await radar.imagenes(c))["frames"]] == [100, 700]
        png, ok = await radar.tesela(c, 700, 6, 32, 23)
        assert ok and png.endswith(b"DATOS") and log[-1] == "https://tilecache.rainviewer.com/v2/radar/def/256/6/32/23/2/1_1.png"
        n = len(log)
        assert (await radar.tesela(c, 700, 6, 32, 23))[1] and len(log) == n          # de la caché
        assert await radar.tesela(c, 999, 6, 32, 23) == (radar.VACIO, False)          # imagen desconocida
        assert await radar.tesela(c, 700, 9, 1, 1) == (radar.VACIO, False)            # zoom > 7
        assert await radar.tesela(c, 700, 3, 8, 0) == (radar.VACIO, False)            # fuera de la rejilla
    assert radar.VACIO.startswith(b"\x89PNG") and len(radar.VACIO) < 2000


def test_serie_de_kp():
    from meteoguilda import radio
    rows = [{"time_tag": "2026-12-04T00:00:00", "kp": 2.0, "observed": "observed"}, {"time_tag": "2026-12-06T21:00:00", "kp": 5.33, "observed": "predicted"},
            {"time_tag": "x", "kp": "nan?", "observed": "predicted"}]
    s = radio.parse_kp_serie(rows)
    assert s[0] == {"t": "2026-12-04T00:00:00Z", "kp": 2.0, "tipo": "observed"} and s[1]["kp"] == 5.33 and len(s) == 2
    assert radio.parse_kp_serie([["time_tag", "kp", "observed"], ["2026-12-04 03:00:00", "1.67", "estimated"]])[0]["tipo"] == "estimated"
