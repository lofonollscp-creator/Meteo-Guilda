"""Conversaciones del asistente en la cuenta (API, MCP y herramienta del asistente) y las alertas nuevas: helada, calor, nieve y apertura de una banda HF."""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from meteoguilda import alertas, assistant_tools, conversaciones, db
from tests.test_api import api  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

AHORA = datetime(2031, 1, 5, 9, tzinfo=timezone.utc)        # 10:00 en Madrid: de día
BRESCA = {"lat": 41.5, "lon": 2.4, "nombre": "Bresca"}


def _resumen(tmin=4.0, tmax=12.0, nieve=0.0):
    return {"steps": [{"time": f"2031-01-05T{h:02d}:00", "temperature_2m": {"mean": (tmin + tmax) / 2, "min": tmin + i * 0.1, "max": tmax - i * 0.1},
                       "snowfall": {"mean": nieve / 8}, "wind_gusts_10m": {"max": 5.0}, "wind_speed_10m": {"mean": 3.0},
                       "precipitation": {"mean": 0.0}} for i, h in enumerate(range(12, 36, 3))][:8]}


def _fuentes(resumen=None, kp=2.0, sfi=170.0):
    async def r(*_a):
        return resumen or _resumen()

    async def s():
        return {"kp": kp, "sfi": sfi}

    async def nada(*_a):
        return {}
    return alertas.Fuentes(resumen=r, mar=nada, tropo=nada, solar=s, pasos=nada, avisos=nada)


def _evalua(tipo, params, f):
    p = alertas.validar(tipo, params)
    return asyncio.run(alertas.evaluar({"id": 1, "tipo": tipo, "params": p}, alertas._Memo(f), dict(alertas.DEF_PREFS), AHORA))


def test_helada_calor_y_nieve():
    frio = _fuentes(_resumen(tmin=-3.0, tmax=4.0, nieve=6.0))
    d = _evalua("meteo", {**BRESCA, "variable": "helada", "umbral": 0}, frio)
    assert d and d[0]["titulo"] == "Helada prevista · Bresca" and "Mínima de -3" in d[0]["cuerpo"]
    assert _evalua("meteo", {**BRESCA, "variable": "helada", "umbral": -5}, frio) == []          # la mínima (-3) no baja hasta -5
    assert _evalua("meteo", {**BRESCA, "variable": "nieve", "umbral": 5}, frio)[0]["titulo"] == "Nieve prevista · Bresca"
    assert _evalua("meteo", {**BRESCA, "variable": "nieve", "umbral": 10}, frio) == []
    assert _evalua("meteo", {**BRESCA, "variable": "calor", "umbral": 30}, frio) == []
    assert "Máxima de 36" in _evalua("meteo", {**BRESCA, "variable": "calor", "umbral": 30}, _fuentes(_resumen(tmin=20, tmax=36)))[0]["cuerpo"]


def test_banda_hf_abierta_en_el_qth():
    d = _evalua("hf", {"modo": "banda", "banda": "10m", **BRESCA}, _fuentes(kp=2, sfi=170))
    assert d and d[0]["titulo"] == "10 m está abierta ahora · Bresca"
    assert _evalua("hf", {"modo": "banda", "banda": "160 m", **BRESCA}, _fuentes()) == []          # de día no hay 160 m
    assert _evalua("hf", {"modo": "banda", "banda": "10 m", **BRESCA}, _fuentes(kp=7)) == []        # tormenta: nota por los suelos
    # sin lugar o banda inventada: 422; el modo de siempre no guarda lugar
    assert alertas.validar("hf", {"modo": "mejora", "lat": 1, "lon": 2}) == {"modo": "mejora", "sfi_min": 120, "kp_max": 3, "kp_min": 5}


def test_validacion_por_api(cli):
    with db.pool().connection() as con:
        con.execute("TRUNCATE alertas, alertas_prefs, alertas_envios, rutas_guardadas")
    assert cli.post("/api/alertas", json={"tipo": "hf", "params": {"modo": "banda", "banda": "10 m"}}).status_code == 422
    assert cli.post("/api/alertas", json={"tipo": "hf", "params": {"modo": "banda", "banda": "11 m", **BRESCA}}).status_code == 422
    assert cli.post("/api/alertas", json={"tipo": "meteo", "params": {**BRESCA, "variable": "helada", "umbral": 10}}).status_code == 422
    r = cli.post("/api/alertas", json={"tipo": "hf", "params": {"modo": "banda", "banda": "15", "nivel": "abierta", **BRESCA}})
    assert r.status_code == 201 and r.json()["params"]["banda"] == "15 m" and r.json()["params"]["lat"] == 41.5
    assert cli.post("/api/alertas", json={"tipo": "meteo", "params": {**BRESCA, "variable": "helada", "umbral": 0}}).status_code == 201
    cat = cli.get("/api/alertas").json()
    assert "helada" in cat["variables"] and "10 m" in cat["bandas_hf"]


def _conv(texto="¿Hace viento en Bresca el sábado?", resp="Rachas de 40 km/h por la tarde.", cuando=None):
    t = (cuando or datetime.now(timezone.utc)).isoformat()
    return {"titulo": None, "fijada": False, "actualizada": t,
            "mensajes": [{"rol": "user", "texto": texto, "fecha": t, "foto": True}, {"rol": "assistant", "texto": resp, "fecha": t, "modelo": "mistral", "fuentes": ["prevision"]}]}


def test_conversaciones_crud_busqueda_y_sin_pisar(cli):
    with db.pool().connection() as con:
        con.execute("TRUNCATE conversaciones")
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    assert cli.put(f"/api/conversaciones/{a}", json=_conv()).json() == {"id": a, "guardada": True}
    assert cli.put(f"/api/conversaciones/{b}", json=_conv("Kp para esta noche", "Kp 3: tranquilo.")).status_code == 200
    assert cli.put("/api/conversaciones/no-es-uuid", json=_conv()).status_code == 422
    lst = cli.get("/api/conversaciones").json()["conversaciones"]
    assert {c["id"] for c in lst} == {a, b} and lst[0]["fotos"] in (0, 1)
    assert [c["id"] for c in cli.get("/api/conversaciones", params={"q": "bresca"}).json()["conversaciones"]] == [a]
    full = cli.get(f"/api/conversaciones/{a}").json()
    assert full["titulo"] == "¿Hace viento en Bresca el sábado?" and full["mensajes"][0]["foto"] is True and "imagen" not in str(full)
    # una copia más antigua (otro dispositivo) no pisa la del servidor
    viejo = _conv("texto viejo", cuando=datetime.now(timezone.utc) - timedelta(days=1))
    assert cli.put(f"/api/conversaciones/{a}", json=viejo).json()["guardada"] is False
    assert cli.get(f"/api/conversaciones/{a}").json()["mensajes"][0]["texto"].startswith("¿Hace viento")
    r = cli.patch(f"/api/conversaciones/{b}", json={"titulo": "Kp", "fijada": True}).json()
    assert r["titulo"] == "Kp" and r["fijada"] is True
    assert cli.get("/api/conversaciones").json()["conversaciones"][0]["id"] == b                 # fijadas primero
    assert cli.delete(f"/api/conversaciones/{b}").status_code == 200 and cli.delete(f"/api/conversaciones/{b}").status_code == 404
    assert cli.get(f"/api/conversaciones/{b}").status_code == 404
    assert [x["id"] for x in conversaciones.de_persona("qa")] == [a]


def test_herramienta_del_asistente_busca_en_lo_guardado(cli):
    with db.pool().connection() as con:
        con.execute("TRUNCATE conversaciones")
    cli.put(f"/api/conversaciones/{uuid.uuid4()}", json=_conv())
    env = assistant_tools.Entorno(app=None, http=None, sub="qa")
    r = asyncio.run(assistant_tools.ejecutar(env, "conversaciones", {"consulta": "rachas"}))
    assert r["ok"] and r["resultado"]["conversaciones"][0]["fragmentos"][0]["texto"].startswith("Rachas de 40")
    sin = asyncio.run(assistant_tools.ejecutar(assistant_tools.Entorno(app=None, http=None), "conversaciones", {"consulta": "x"}))
    assert sin["ok"] is False
    assert "conversaciones" in assistant_tools.catalogo_texto()


def test_propuesta_de_alerta_de_banda_y_helada():
    env = assistant_tools.Entorno(app=None, http=None, casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = asyncio.run(assistant_tools.ejecutar(env, "crear_alerta", {"tipo": "hf", "modo": "banda", "banda": "10m"}))
    assert r["ok"] and r["tarjeta"]["alerta"]["params"]["banda"] == "10 m" and r["tarjeta"]["alerta"]["params"]["lat"] == 41.49
    r = asyncio.run(assistant_tools.ejecutar(env, "crear_alerta", {"tipo": "hf", "kp": 6}))
    assert r["tarjeta"]["alerta"]["params"] == {"modo": "tormenta", "kp_min": 6.0}


async def test_mcp_conversaciones(api, monkeypatch):  # noqa: F811
    import httpx

    from meteoguilda import main, mcp_server
    monkeypatch.setenv("MG_ADMIN_TOKEN", "ci-admin")
    with db.pool().connection() as con:
        con.execute("TRUNCATE conversaciones")
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"list_conversations", "get_conversation", "update_conversation", "delete_conversation"} <= nombres
    monkeypatch.setattr(mcp_server, "_who", lambda ctx: {"sub": "mcp-ana", "email": "ana@x.test"})
    cid = str(uuid.uuid4())
    with db.pool().connection() as con:
        con.execute("INSERT INTO conversaciones (sub, id, mensajes) VALUES ('mcp-ana', %s, %s)", [cid, '[{"rol":"user","texto":"¿Abre 10 m?"}]'])
    async with main.app.router.lifespan_context(main.app):
        monkeypatch.setattr(mcp_server, "_client", httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t"))
        assert "Abre 10 m" in str(await mcp_server.mcp.call_tool("list_conversations", {}))
        await mcp_server.mcp.call_tool("update_conversation", {"conversation_id": cid, "title": "Diez metros", "pinned": True})
        assert "Diez metros" in str(await mcp_server.mcp.call_tool("get_conversation", {"conversation_id": cid}))
        await mcp_server.mcp.call_tool("delete_conversation", {"conversation_id": cid})
    with db.pool().connection() as con:
        assert con.execute("SELECT count(*) AS n FROM conversaciones").fetchone()["n"] == 0
