"""Paquete E: mis actividades con mis límites y las franjas en que se cumplen (API, alerta, MCP y herramienta del asistente)."""
import asyncio
from datetime import datetime, timezone

from meteoguilda import alertas, db, mcp_server, mis_actividades
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

AHORA = datetime(2031, 1, 6, 6, 0, tzinfo=timezone.utc)          # lunes 6 de enero de 2031, 07:00 en UTC+1


def _paso(hora: str, temp=12.0, lluvia=0.0, racha_ms=5.0, nubes=20):
    return {"time": hora, "temperature_2m": {"mean": temp}, "precipitation": {"mean": lluvia}, "wind_speed_10m": {"mean": 2.0},
            "wind_gusts_10m": {"max": racha_ms}, "cloud_cover": {"mean": nubes}, "cape": {"max": 0}, "confidence": "alta"}


def _resumen():
    # tramos locales (UTC+1) del lunes 6: 06, 09 (racha fuerte), 12, 15, 18 (lluvia en un modelo), 21; martes 7: 09, 12
    pasos = [_paso("2031-01-06T06:00"), _paso("2031-01-06T09:00", racha_ms=12.0), _paso("2031-01-06T12:00"), _paso("2031-01-06T15:00", temp=14.0),
             _paso("2031-01-06T18:00", lluvia=0.4), _paso("2031-01-06T21:00", temp=6.0), _paso("2031-01-07T09:00"), _paso("2031-01-07T12:00")]
    return {"utc_offset_s": 3600, "steps": pasos, "models": ["a", "b"],
            "por_modelo": {"precipitation": {"a": [0, 0, 0, 0, 0.8, 0, 0, 0], "b": [0, 0, 0, 0, 0, 0, 0, 0]}}}


CORRER = {"nombre": "Correr", "limites": {"temp_min": 8, "temp_max": 24, "racha_max": 30, "lluvia_max": 0.2, "prob_lluvia_max": 30, "sin_tormenta": True},
          "desde": 7, "hasta": 21, "dias": [0, 1, 2, 3, 4], "duracion_h": 3, "base": None, "icono": None, "lugar": None}


def test_franjas_con_mis_limites():
    v = mis_actividades.ventanas(_resumen(), CORRER, AHORA)
    franjas = [(w["desde"], w["hasta"]) for w in v["ventanas"]]
    # 09 falla por rachas (43 km/h), 18 por lluvia y 50 % de modelos, 21 fuera de franja (y frío); 06 fuera de franja
    assert ("2031-01-06T12:00", "2031-01-06T18:00") in franjas and ("2031-01-07T09:00", "2031-01-07T15:00") in franjas and len(franjas) == 2
    assert v["proxima"]["desde"] == "2031-01-06T12:00" and v["proxima"]["dia"] == "lunes" and v["proxima"]["temp_c"] == [12, 14]
    assert v["proxima"]["desde_utc"] == "2031-01-06T11:00:00+00:00" and v["proxima"]["confianza"] == "alta"
    assert v["frase"].startswith("Correr: lunes de 12:00 a 18:00")
    solo_finde = {**CORRER, "dias": [5, 6]}
    v = mis_actividades.ventanas(_resumen(), solo_finde, AHORA)
    assert v["ventanas"] == [] and v["casi"] is None and "ninguna franja" in v["frase"]
    estricto = {**CORRER, "limites": {**CORRER["limites"], "temp_min": 20}}
    v = mis_actividades.ventanas(_resumen(), estricto, AHORA)
    assert v["ventanas"] == [] and v["casi"]["fallos"] == ["frío (12 °C)"] and "frío" in v["frase"]
    largo = {**CORRER, "duracion_h": 7}
    assert mis_actividades.ventanas(_resumen(), largo, AHORA)["ventanas"] == []
    noche = {**CORRER, "desde": 21, "hasta": 7, "dias": list(range(7)), "limites": {"temp_min": 0}}
    assert [w["desde"] for w in mis_actividades.ventanas(_resumen(), noche, AHORA)["ventanas"]] == ["2031-01-06T06:00", "2031-01-06T21:00"]


def test_plantillas():
    p = {x["base"]: x for x in mis_actividades.plantillas()}
    assert p["dron"]["limites"]["racha_max"] == 22 and p["dron"]["icono"] == "airplane" and p["estrellas"]["limites"]["nubes_max"] == 15
    assert p["estrellas"]["desde"] == 21 and p["estrellas"]["hasta"] == 5


def test_api_crear_ventanas_avisar_y_borrar(cli):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("TRUNCATE actividades, alertas")
    r = cli.post("/api/actividades", json={"nombre": "Paseo", "limites": {"temp_min": 5, "temp_max": 20, "racha_max": 40}, "desde": 0, "hasta": 24})
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["dias"] == list(range(7)) and not a["avisar"] and a["lugar"] is None
    assert cli.get(f"/api/actividades/{a['id']}/ventanas").status_code == 422                         # sin lugar
    v = cli.get(f"/api/actividades/{a['id']}/ventanas", params={"lat": 42.7, "lon": 0.9}).json()
    assert v["total"] >= 1 and v["ventanas"][0]["temp_c"] == [9, 9]
    lluvia = cli.post("/api/actividades", json={"nombre": "Colada", "base": "colada", "lugar": {"lat": 42.71234, "lon": 0.9, "nombre": "Casa"}}).json()
    assert lluvia["limites"]["temp_min"] == 10 and lluvia["lugar"]["lat"] == 42.71 and lluvia["icono"] == "tshirt"
    m = cli.get("/api/actividades/mejor").json()["actividades"]
    nombres = {x["nombre"]: x for x in m}
    assert not nombres["Paseo"]["disponible"] and nombres["Colada"]["disponible"] and nombres["Colada"]["proxima"] is None
    assert "frío" in nombres["Colada"]["frase"] or "lluvia" in nombres["Colada"]["frase"]
    # avisar: crea la alerta de tipo actividad; sin lugar, 422
    assert cli.patch(f"/api/actividades/{a['id']}", json={"avisar": True}).json()["avisar"] is False      # sin lugar no se puede: se queda apagado
    c = cli.patch(f"/api/actividades/{lluvia['id']}", json={"avisar": True, "nombre": "Tender"}).json()
    assert c["avisar"] and c["nombre"] == "Tender"
    al = cli.get("/api/alertas").json()["alertas"]
    assert [(x["tipo"], x["nombre"], x["params"]["actividad_id"]) for x in al] == [("actividad", "Tender", lluvia["id"])]
    assert cli.get("/api/actividades").json()["actividades"][1]["avisar"]
    assert cli.delete(f"/api/actividades/{lluvia['id']}").json()["ok"]
    assert cli.get("/api/alertas").json()["alertas"] == []
    assert cli.delete(f"/api/actividades/{lluvia['id']}").status_code == 404
    en = {"Accept-Language": "en"}
    r = cli.post("/api/actividades", json={"nombre": "X", "limites": {"temp_min": 20, "temp_max": 10}}, headers=en)
    assert r.status_code == 422 and r.json()["detail"] == "The minimum temperature must be lower than the maximum"
    r = cli.post("/api/actividades", json={"nombre": "X", "limites": {"sin_tormenta": True}}, headers=en)
    assert r.status_code == 422 and r.json()["detail"].startswith("Set at least one limit")
    r = cli.post("/api/actividades", json={"nombre": "X", "base": "parapente"}, headers=en)
    assert r.status_code == 422 and r.json()["detail"].startswith("Unknown template. Options: senderismo")
    with db.pool().connection() as con:
        for k in range(mis_actividades.MAX_ACTIVIDADES - 1):
            con.execute("INSERT INTO actividades (sub, nombre, limites) VALUES ('qa', %s, '{\"temp_min\": 1}')", [f"a{k}"])
    r = cli.post("/api/actividades", json={"nombre": "Otra", "base": "dron"}, headers=en)
    assert r.status_code == 409 and r.json()["detail"] == f"Maximum {mis_actividades.MAX_ACTIVIDADES} activities; delete one first"
    assert mis_actividades.borrar_de("qa") == mis_actividades.MAX_ACTIVIDADES


def test_probar_sin_cuenta(cli):  # noqa: F811
    r = cli.post("/api/actividades/probar", json={"actividad": {"nombre": "Bici", "base": "ciclismo"}, "lat": 42.7, "lon": 0.9}).json()
    assert r["actividad"]["limites"]["racha_max"] == 35 and r["actividad"]["desde"] == 8 and r["actividad"]["hasta"] == 20
    # con lluvia en todos los modelos casi siempre: como mucho el último tramo (incompleto en los datos simulados) pasa
    assert len(r["ventanas"]) <= 1 and r["total"] <= 1
    assert len(cli.get("/api/actividades/plantillas").json()["plantillas"]) == 6


def test_alerta_de_actividad_una_vez_por_franja(cli):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("TRUNCATE actividades, alertas")
    a = cli.post("/api/actividades", json={**{k: v for k, v in CORRER.items() if k not in ("base", "icono", "lugar")},
                                           "lugar": {"lat": 41.5, "lon": 2.3, "nombre": "el parque"}, "avisar": True}).json()
    alerta = cli.get("/api/alertas").json()["alertas"][0]

    async def resumen(lat, lon):
        return _resumen()
    f = alertas.Fuentes(resumen=resumen, mar=None, tropo=None, solar=None, pasos=None, avisos=None)
    d = asyncio.run(alertas.evaluar({**alerta, "id": alerta["id"]}, alertas._Memo(f), alertas.DEF_PREFS, AHORA, "qa"))
    assert len(d) == 1 and d[0]["titulo"] == "Buen momento: Correr en el parque" and d[0]["cuerpo"].startswith("Hoy de 12:00 a 18:00")
    assert d[0]["clave"] == f"act:{alerta['id']}:2031-01-06T11"
    lejos = datetime(2031, 1, 4, 6, 0, tzinfo=timezone.utc)            # dos días antes: la franja empieza a más de 36 h
    assert asyncio.run(alertas.evaluar(alerta, alertas._Memo(f), alertas.DEF_PREFS, lejos, "qa")) == []
    assert cli.post("/api/alertas", json={"tipo": "actividad", "params": {"actividad_id": 999999}}).status_code == 404
    assert cli.delete(f"/api/actividades/{a['id']}").json()["ok"]


async def test_mcp_actividades(api_simulada):  # noqa: F811
    await mcp_server.my_activities(ctx=_ctx("sub-ana"))
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/actividades" and req.headers["x-act-as"] == "sub-ana"
    await mcp_server.save_activity(ctx=_ctx("sub-ana"), name="Correr", limits={"racha_max": 30}, lat=41.5, lon=2.3, notify=True)
    assert api_simulada.vistas[-1].method == "POST" and b'"avisar":true' in api_simulada.vistas[-1].content.replace(b" ", b"")
    await mcp_server.save_activity(ctx=_ctx("sub-ana"), name="Correr", activity_id=7, to_hour=22)
    assert api_simulada.vistas[-1].method == "PATCH" and api_simulada.vistas[-1].url.path == "/api/actividades/7"
    await mcp_server.best_windows(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/actividades/mejor"
    await mcp_server.best_windows(ctx=_ctx("sub-ana"), activity_id=7, lat=1, lon=2)
    assert api_simulada.vistas[-1].url.path == "/api/actividades/7/ventanas" and api_simulada.vistas[-1].url.params["lat"] == "1"
    await mcp_server.delete_activity(ctx=_ctx("sub-ana"), activity_id=7)
    assert api_simulada.vistas[-1].method == "DELETE"
    await mcp_server.try_activity_limits(lat=1, lon=2, template="dron")
    assert api_simulada.vistas[-1].url.path == "/api/actividades/probar"


async def test_asistente_mejor_momento(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, kw.get("params"), kw.get("json")))
        if path == "/api/actividades":
            if method == "POST":
                return {"id": 3, **kw["json"]}
            return {"actividades": [{"id": 5, "nombre": "Correr", "lugar": None}]}
        if path == "/api/actividades/5/ventanas" or path == "/api/actividades/3/ventanas":
            return {"actividad": {}, "lugar": {}, "frase": "Correr: martes…", "ventanas": [], "casi": None, "ahora": None, "criterio": ""}
        if path == "/api/actividades/mejor":
            return {"actividades": [{"nombre": "Correr", "frase": "Correr: martes…", "proxima": {"desde": "x"}}]}
        if path == "/api/actividades/probar":
            return {"actividad": kw["json"]["actividad"], "frase": "Dron…", "ventanas": [], "casi": None, "criterio": ""}
        raise AssertionError(path)
    monkeypatch.setattr(at, "_api", api)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "mejor_momento", {"actividad": "correr"})
    assert r["ok"] and llamadas[-1][1] == "/api/actividades/5/ventanas" and llamadas[-1][2] == {"lat": 41.49, "lon": 2.36}
    r = await at.ejecutar(env, "mejor_momento", {})
    assert r["ok"] and r["resultado"]["actividades"][0]["frase"] == "Correr: martes…"
    r = await at.ejecutar(env, "mejor_momento", {"actividad": "dron", "racha_max": "18"})
    act = llamadas[-1][3]["actividad"]
    assert llamadas[-1][1] == "/api/actividades/probar" and act["base"] == "dron" and act["limites"]["racha_max"] == 18 and act["limites"]["temp_min"] == -5
    r = await at.ejecutar(env, "mejor_momento", {"actividad": "Pádel", "accion": "guardar", "temp_min": 10, "avisar": "sí", "dias": [5, 6]})
    post = next(c for c in llamadas if c[0] == "POST" and c[1] == "/api/actividades")[3]
    assert r["ok"] and post["nombre"] == "Pádel" and post["avisar"] and post["lugar"]["nombre"] == "Premià de Mar" and post["dias"] == [5, 6]
    sin = at.Entorno(app=None, http=None, sub=None, casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    assert not (await at.ejecutar(sin, "mejor_momento", {"accion": "guardar", "actividad": "dron"}))["ok"]
    assert "mejor_momento" in at.catalogo_texto()
