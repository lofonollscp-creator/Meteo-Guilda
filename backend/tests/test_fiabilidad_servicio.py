"""Paquete N: reserva de cuota de Open-Meteo para las personas, aviso de datos guardados y estado del servicio (API, MCP y asistente)."""
import asyncio
import time

import httpx
import pytest

from meteoguilda import cuota as cuota_mod, estado, main, mcp_server
from meteoguilda import assistant_tools as at
from meteoguilda.cuota import Cuota, CuotaAgotada
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401

PESADA = "https://api.open-meteo.com/v1/forecast?latitude=" + ",".join(["1"] * 200)


def test_el_fondo_deja_reserva_para_las_personas():
    c = Cuota()
    tok = cuota_mod.ORIGEN.set("fondo:pruebas")
    try:
        c.antes(PESADA, 1000.0)                          # 200 de 300 (50 % de 600 por minuto)
        with pytest.raises(CuotaAgotada, match="reserva"):
            c.antes(PESADA, 1001.0)
    finally:
        cuota_mod.ORIGEN.reset(tok)
    c.antes(PESADA, 1002.0)                              # una persona sí puede (400 de 480)
    e = c.estado(1003.0)
    assert e["evitadas_al_fondo"] == 1 and e["por_origen"] == {"fondo:pruebas": 1, "usuario": 1} and e["reserva_fondo"] == 0.5


async def test_en_fondo_marca_tambien_las_tareas_hijas():
    vistos = []

    async def bucle():
        vistos.append(cuota_mod.ORIGEN.get())
        await asyncio.create_task(hija())

    async def hija():
        vistos.append(cuota_mod.ORIGEN.get())
    await asyncio.create_task(cuota_mod.en_fondo("x", bucle()))
    assert vistos == ["fondo:x", "fondo:x"] and cuota_mod.ORIGEN.get() == "usuario"


def test_datos_guardados_dice_cuanto_tienen_y_por_que():
    hit = (time.time() - 3 * 3600, {"tramos": [1]})
    d = main.datos_guardados(hit, CuotaAgotada("x"))
    assert d["tramos"] == [1] and d["datos_guardados"]["edad_min"] == 180 and "límite" in d["datos_guardados"]["motivo"]
    assert "no responde" in main.datos_guardados(hit, httpx.ConnectError("x"))["datos_guardados"]["motivo"]
    assert "datos_guardados" not in hit[1]


def test_frase_publica():
    om = {"frenado": True, "frenado_hasta": time.time() + 3600, "porcentaje": {"dia": 100}}
    assert estado._frase_publica(om, 10, {})[0] == "mal"
    assert estado._frase_publica({"frenado": False, "porcentaje": {"dia": 75}}, 10, {})[0] == "aviso"
    assert estado._frase_publica({"frenado": False, "porcentaje": {"dia": 5}}, 4000, {})[0] == "aviso"
    n, f = estado._frase_publica({"frenado": False, "porcentaje": {"dia": 5}}, 10, {"repetidores": {"pendientes": 3}, "radiodifusion": {"pendientes": 2}})
    assert n == "ok" and "5 coberturas" in f


def test_estado_publico_sin_base(monkeypatch):
    monkeypatch.setattr(estado.db, "available", lambda: False)
    r = estado.publico()
    assert r["nivel"] in ("ok", "aviso", "mal") and r["frase"] and r["base_datos"] is False and "claves" not in r


async def test_mcp_y_asistente(api_simulada, monkeypatch):  # noqa: F811
    assert "service_status" in {t.name for t in await mcp_server.mcp.list_tools()}
    await mcp_server.service_status()
    assert api_simulada.vistas[-1].url.path == "/api/estado-servicio"
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append(path)
        return {"nivel": "ok", "frase": "Todo funciona."}
    monkeypatch.setattr(at, "_api", api)
    r = await at.ejecutar(at.Entorno(app=None, http=None, sub=None), "estado_servicio", {})
    assert r["ok"] and llamadas == ["/api/estado-servicio"] and "estado_servicio" in at.catalogo_texto()
