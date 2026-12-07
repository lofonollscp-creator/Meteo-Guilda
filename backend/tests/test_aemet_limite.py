"""Turno común de AEMET: un 429 en un módulo pausa a todos y respeta Retry-After; mientras dura no se llama."""
import asyncio
import time

import httpx
import pytest

from meteoguilda import aemet_limite, aemet_prevision, estado


@pytest.fixture(autouse=True)
def limpio(monkeypatch):
    monkeypatch.setattr(aemet_limite, "_estado", {"frenado_hasta": 0.0, "seguidos": 0, "ult_429": 0.0, "n_429": 0, "llamadas": 0, "ult_ok": 0.0})
    monkeypatch.setattr(aemet_limite, "_siguiente", 0.0)
    monkeypatch.setattr(aemet_limite, "_lock", None)
    monkeypatch.setattr(aemet_limite, "INTERVALO_S", 0.0)


def _cliente(codigo, cabeceras=None, cuenta=None):
    def h(req):
        if cuenta is not None:
            cuenta.append(str(req.url))
        return httpx.Response(codigo, headers=cabeceras or {}, json={"estado": 200, "datos": "https://datos.example/x"})
    return httpx.AsyncClient(transport=httpx.MockTransport(h))


def test_429_pausa_a_todos_y_respeta_retry_after():
    llamadas = []

    async def run():
        async with _cliente(429, {"retry-after": "120"}, llamadas) as c:
            with pytest.raises(aemet_limite.Frenado):
                await aemet_limite.get(c, "https://opendata.aemet.es/a")
            with pytest.raises(aemet_limite.Frenado):                 # otro módulo: ni llama
                await aemet_limite.get(c, "https://opendata.aemet.es/b")
    asyncio.run(run())
    assert len(llamadas) == 1
    e = aemet_limite.estado()
    assert e["limitada"] and 100 < e["espera_s"] <= 120 and e["limites_429"] == 1


def test_la_pausa_crece_si_sigue_limitando():
    a = aemet_limite.limitar()
    aemet_limite._estado["frenado_hasta"] = 0
    b = aemet_limite.limitar()
    assert b == 2 * a
    aemet_limite.bien()
    assert aemet_limite._estado["seguidos"] == 0


def test_prevision_devuelve_none_si_esta_limitada():
    aemet_limite.limitar()

    async def run():
        async with _cliente(200) as c:
            return await aemet_prevision._dos_pasos(c, "/x")
    assert asyncio.run(run()) is None


def test_estado_publico_lo_dice():
    aemet_limite.limitar()
    nivel, frase = estado._frase_publica({"porcentaje": {}}, 60, {}, estado.aemet_publico())
    assert nivel == "aviso" and "AEMET limita" in frase


def test_turno_espacia_las_peticiones(monkeypatch):
    monkeypatch.setattr(aemet_limite, "INTERVALO_S", 0.05)

    async def run():
        t = time.time()
        for _ in range(3):
            await aemet_limite.turno()
        return time.time() - t
    assert asyncio.run(run()) >= 0.09
