"""Herramientas del MCP sin test hasta ahora, con la API simulada (httpx.MockTransport): qué endpoint llaman, con qué parámetros,
que las de la cuenta exigen identidad OAuth y la mandan como identidad delegada, y que los errores de la API llegan legibles."""
import json
from types import SimpleNamespace

import httpx
import pytest

from meteoguilda import mcp_server
from meteoguilda.mcp_server import ErrorLegible


@pytest.fixture
def api_simulada(monkeypatch):
    vistas: list[httpx.Request] = []
    respuestas: dict[str, httpx.Response] = {}

    def responder(req: httpx.Request) -> httpx.Response:
        vistas.append(req)
        if req.url.path in respuestas:
            return respuestas[req.url.path]
        return httpx.Response(200, json={"ruta": req.url.path, "ok": True})

    monkeypatch.setenv("MG_ADMIN_TOKEN", "admin-de-prueba")
    monkeypatch.setattr(mcp_server, "_client", httpx.AsyncClient(transport=httpx.MockTransport(responder), base_url="http://api"))
    return SimpleNamespace(vistas=vistas, respuestas=respuestas)


def _ctx(sub: str | None):
    h = {"x-mg-sub": sub, "x-mg-email": "ana@example.test"} if sub else {}
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(headers=h)))


@pytest.mark.parametrize("herr, args, ruta, params", [
    ("get_official_warnings", {"lat": 42.7, "lon": 0.85}, "/api/avisos", {"lat": "42.7", "lon": "0.85"}),
    ("radio_operating_windows", {"lat": 42.7, "lon": 0.85, "mode": "portatil"}, "/api/radio/ventanas", {"modo": "portatil"}),
    ("get_sea_state", {"lat": 41.4, "lon": 2.2}, "/api/mar", {"lat": "41.4"}),
    ("model_accuracy", {"lat": 42.7, "lon": 0.85, "days": 14}, "/api/precision", {"dias": "14"}),
])
async def test_herramientas_publicas_llaman_a_su_endpoint(api_simulada, herr, args, ruta, params):
    res = await getattr(mcp_server, herr)(**args)
    req = api_simulada.vistas[-1]
    assert res["ruta"] == ruta and req.method == "GET"
    assert params.items() <= dict(req.url.params).items()
    assert "x-act-as" not in req.headers and "x-admin-token" not in req.headers       # sin identidad: no se delega nada


async def test_compare_places_limpia_nombres_y_limita_a_4(api_simulada):
    lugares = [{"lat": 41 + i, "lon": 2, "name": f"A;B,{i}"} for i in range(6)]
    await mcp_server.compare_places(lugares)
    pts = api_simulada.vistas[-1].url.params["pts"]
    assert pts.count(";") == 3 and "A B 0" in pts and "A;B" not in pts


@pytest.mark.parametrize("herr, args", [("get_my_verified_places", {}), ("set_my_verified_places", {"places": [{"lat": 1, "lon": 2}]}),
                                        ("model_verification_report", {})])
async def test_herramientas_de_cuenta_exigen_oauth(api_simulada, herr, args):
    with pytest.raises(ErrorLegible, match="OAuth"):
        await getattr(mcp_server, herr)(ctx=_ctx(None), **args)
    assert not api_simulada.vistas                                                    # ni siquiera llama a la API


async def test_herramientas_de_cuenta_actuan_en_nombre_de_la_persona(api_simulada):
    await mcp_server.set_my_verified_places(ctx=_ctx("sub-ana"), places=[{"lat": 42.7, "lon": 0.85, "nombre": "Casa"}])
    req = api_simulada.vistas[-1]
    assert req.method == "PUT" and req.url.path == "/api/verificacion/mis-lugares"
    assert req.headers["x-act-as"] == "sub-ana" and req.headers["x-admin-token"] == "admin-de-prueba"
    assert json.loads(req.content) == {"lugares": [{"lat": 42.7, "lon": 0.85, "nombre": "Casa"}]}
    res = await mcp_server.get_my_verified_places(ctx=_ctx("sub-ana"))
    assert res["ruta"] == "/api/verificacion/mis-lugares" and api_simulada.vistas[-1].headers["x-act-as"] == "sub-ana"
    await mcp_server.model_verification_report(ctx=_ctx("sub-ana"), month="2026-11")
    assert api_simulada.vistas[-1].url.params["mes"] == "2026-11"


async def test_plan_outing_con_y_sin_identidad(api_simulada):
    wp = [{"lat": 42.7, "lon": 0.85}, {"lat": 42.75, "lon": 0.9}]
    await mcp_server.plan_outing(ctx=_ctx(None), kind="monte", waypoints=wp)
    req = api_simulada.vistas[-1]
    assert req.method == "POST" and req.url.path == "/api/salidas" and "x-act-as" not in req.headers
    with pytest.raises(ErrorLegible, match="OAuth"):                                 # una ruta guardada es de alguien: exige identidad
        await mcp_server.plan_outing(ctx=_ctx(None), kind="monte", route_id=7)
    await mcp_server.plan_outing(ctx=_ctx("sub-ana"), kind="monte", route_id=7)
    req = api_simulada.vistas[-1]
    assert req.headers["x-act-as"] == "sub-ana" and json.loads(req.content)["ruta_id"] == 7


async def test_error_de_la_api_llega_legible(api_simulada):
    api_simulada.respuestas["/api/mar"] = httpx.Response(429, json={"detail": "Demasiadas consultas; inténtalo más tarde"})
    with pytest.raises(ErrorLegible, match="429: Demasiadas consultas"):
        await mcp_server.get_sea_state(lat=41.4, lon=2.2)


async def test_respuesta_grande_va_por_enlace(api_simulada, monkeypatch):
    grande = {"lugares": [{"n": "x" * 100, "i": i} for i in range(1000)]}
    api_simulada.respuestas["/api/verificacion/informe"] = httpx.Response(200, json=grande)
    api_simulada.respuestas["/api/descargas"] = httpx.Response(200, json={"url": "https://radio.example.test/api/descargar/tok"})
    res = await mcp_server.model_verification_report(ctx=_ctx("sub-ana"))
    assert res["respuesta_grande"] and "descargar" in json.dumps(res["descarga"])
    sub = [r for r in api_simulada.vistas if r.url.path == "/api/descargas"][0]
    assert json.loads(sub.content)["sub"] == "sub-ana" and sub.headers["x-admin-token"] == "admin-de-prueba"


def test_el_middleware_descarta_identidades_falsificadas():
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    inner = Starlette(routes=[Route("/", lambda r: JSONResponse({"sub": r.headers.get("x-mg-sub")}))])
    c = TestClient(mcp_server._Bearer(inner, "clave-fija", introspect=lambda b: {"sub": "sub-ana"} if b == "tok-ana" else None))
    assert c.get("/", headers={"authorization": "Bearer clave-fija", "x-mg-sub": "sub-bea"}).json() == {"sub": None}
    assert c.get("/", headers={"authorization": "Bearer tok-ana", "x-mg-sub": "sub-bea"}).json() == {"sub": "sub-ana"}
    assert c.get("/", headers={"authorization": "Bearer otro", "x-mg-sub": "sub-ana"}).status_code == 401
