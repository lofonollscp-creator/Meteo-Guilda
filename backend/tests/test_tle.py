"""TLE sin bloqueo: una fuente caída (CelesTrak desde el servidor) no puede frenar /api/radio/ventanas."""
import asyncio
import time

import httpx
import pytest

from meteoguilda import satellites as sat

L1 = "1 25544U 98067A   19343.69339541  .00001764  00000-0  38792-4 0  9991"
L2 = "2 25544  51.6439 211.2001 0007417  17.6667  85.6398 15.50103472202482"
ISS_TXT = f"ISS (ZARYA)\n{L1}\n{L2}\n"
AMSAT_TXT = f"ISS\n{L1}\n{L2}\nSO-50\n{L1.replace('25544', '27607')}\n{L2.replace('25544', '27607')}\n"


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    for d in (sat._mem, sat._reintento, sat._tareas):
        d.clear()
    db: dict[str, tuple[float, str]] = {}
    monkeypatch.setattr(sat, "_db_get_ts", lambda k: db.get(k))
    monkeypatch.setattr(sat, "_db_put", lambda k, v: db.__setitem__(k, (time.time(), v)))
    yield db
    for d in (sat._mem, sat._reintento, sat._tareas):
        d.clear()


def cliente(llamadas: list[str]) -> httpx.AsyncClient:
    def h(req: httpx.Request) -> httpx.Response:
        llamadas.append(req.url.host)
        if "celestrak" in req.url.host:
            raise httpx.ConnectTimeout("bloqueado", request=req)
        return httpx.Response(200, text=ISS_TXT if "ariss" in req.url.host else AMSAT_TXT)
    return httpx.AsyncClient(transport=httpx.MockTransport(h))


async def test_sin_copia_espera_y_una_fuente_caida_no_impide_el_resto():
    llamadas: list[str] = []
    async with cliente(llamadas) as c:
        tles = await sat.load_tles(c)
    assert {t["norad"] for t in tles} == {25544, 27607}
    assert next(t for t in tles if t["norad"] == 25544)["name"] == "ISS (ZARYA)"  # ARISS manda
    assert sat._reintento.get("amateur", 0) > time.time()  # CelesTrak queda en espera
    assert sat.edad_h() == 0.0


async def test_tras_un_fallo_no_se_reintenta_hasta_pasado_el_plazo():
    llamadas: list[str] = []
    async with cliente(llamadas) as c:
        await sat.load_tles(c)
        n = llamadas.count("celestrak.org")
        await sat.load_tles(c)
        await asyncio.sleep(0)
    assert llamadas.count("celestrak.org") == n


async def test_copia_caducada_se_sirve_al_momento_y_se_renueva_en_fondo(limpio):
    viejo = time.time() - sat.TTL - 60
    limpio["tle:iss"] = (viejo, ISS_TXT)
    lento = asyncio.Event()

    async def h(req: httpx.Request) -> httpx.Response:
        await lento.wait()
        return httpx.Response(200, text=ISS_TXT)

    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        t0 = time.perf_counter()
        tles = await sat.load_tles(c)
        assert time.perf_counter() - t0 < 0.5
        assert [t["norad"] for t in tles] == [25544]
        assert "iss" in sat._tareas  # renovando en segundo plano
        lento.set()
        await asyncio.gather(*list(sat._tareas.values()))
    assert sat._mem["iss"][0] > viejo
