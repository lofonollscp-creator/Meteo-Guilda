"""Paquete D: el tiempo en un momento concreto (citas del calendario): API, MCP y herramienta del asistente."""
from datetime import datetime, timedelta, timezone

from meteoguilda import assistant_tools as at
from meteoguilda import mcp_server, momento
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def _h(horas: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=horas)).replace(microsecond=0).isoformat()


def test_un_momento_y_varios(cli):  # noqa: F811
    r = cli.get("/api/prevision/momento", params={"lat": 42.7, "lon": 0.9, "hora": _h(5)}).json()
    assert r["disponible"] and r["prob_lluvia_pct"] == 100 and r["cielo"] == "Lluvia débil" and r["temp_c"] == 9.0
    assert "Lleva paraguas" in r["consejos"] and "Lleva abrigo" in r["consejos"] and "paraguas" in r["frase"]
    assert cli.get("/api/prevision/momento", params={"lat": 42.7, "lon": 0.9, "hora": _h(24 * 10)}).json()["motivo"].startswith("Demasiado lejos")
    assert cli.get("/api/prevision/momento", params={"lat": 42.7, "lon": 0.9, "hora": _h(-24)}).json()["motivo"] == "Ya ha pasado"
    v = cli.post("/api/prevision/momento", json={"momentos": [{"lat": 42.7, "lon": 0.9, "hora": _h(3), "id": "a"},
                                                              {"lat": 42.7, "lon": 0.9, "hora": _h(30), "id": "b"}]}).json()["momentos"]
    assert [m["id"] for m in v] == ["a", "b"] and all(m["disponible"] for m in v)
    muchos = [{"lat": 40 + k, "lon": 0.9, "hora": _h(3)} for k in range(9)]
    r = cli.post("/api/prevision/momento", json={"momentos": muchos}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "At most 8 different places per request"


def test_evaluar_nieve_tormenta_y_viento():
    s = {"utc_offset_s": 3600, "steps": [{"time": "2031-01-05T21:00", "temperature_2m": {"mean": 1.0, "min": 0.0, "max": 2.0},
                                          "precipitation": {"mean": 3.0}, "snowfall": {"mean": 2.0}, "wind_speed_10m": {"mean": 10.0},
                                          "wind_gusts_10m": {"max": 20.0}, "cloud_cover": {"mean": 100}, "cape": {"max": 900}, "confidence": "media"}],
         "por_modelo": {"precipitation": {"a": [3.0], "b": [0.0]}}}
    assert momento.indice(s, datetime(2031, 1, 5, 20, 30, tzinfo=timezone.utc)) == 0          # 21:30 locales (UTC+1)
    assert momento.indice(s, datetime(2031, 1, 5, 23, 0, tzinfo=timezone.utc)) is None
    r = momento.evaluar(s, 0)
    assert r["cielo"] == "Nieve" and r["prob_lluvia_pct"] == 50 and r["racha_kmh"] == 72 and r["viento_kmh"] == 36
    assert r["consejos"][0].startswith("Puede nevar") and any("tormentas" in c for c in r["consejos"]) and any("Rachas fuertes" in c for c in r["consejos"])
    assert any("mucho frío" in c for c in r["consejos"])


async def test_mcp_forecast_at(api_simulada):  # noqa: F811
    await mcp_server.forecast_at(lat=41.4, lon=2.2, time_iso="2031-01-05T21:00:00+01:00")
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/prevision/momento" and req.url.params["hora"] == "2031-01-05T21:00:00+01:00"
    await mcp_server.forecast_at_many(moments=[{"lat": 41.4, "lon": 2.2, "hora": "2031-01-05T21:00:00+01:00"}])
    assert api_simulada.vistas[-1].method == "POST"


async def test_asistente_tiempo_evento(monkeypatch):
    vistos = []

    async def api(env, method, path, **kw):
        vistos.append(kw["params"])
        return {"disponible": True, "cielo": "Lluvia débil", "consejos": ["Lleva paraguas"], "lat": 1, "lon": 2, "id": None}

    async def res(env, q):
        return {"name": "Barcelona", "lat": 41.39, "lon": 2.17}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None)
    r = await at.ejecutar(env, "tiempo_evento", {"lugar": "Barcelona", "hora": "2031-01-09T21:00"})
    assert r["ok"] and r["lugar"] == "Barcelona" and vistos[-1]["hora"] == "2031-01-09T21:00:00+01:00" and "lat" not in r["resultado"]
    assert not (await at.ejecutar(env, "tiempo_evento", {"lugar": "Barcelona", "hora": "el jueves"}))["ok"]
    assert "tiempo_evento" in at.catalogo_texto()
