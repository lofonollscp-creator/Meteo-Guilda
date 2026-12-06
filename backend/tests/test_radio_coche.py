"""Paquete M (dic-2026): modo coche (ruta compacta para guiar sin conexión), radios FM para la emisora en CSV de CHIRP, avisos de
propuestas de repetidores y su revisión desde la app, el MCP y el asistente."""
from meteoguilda import assistant_tools as at
from meteoguilda import db, mcp_server
from meteoguilda import radiodifusion as rd
from meteoguilda import repetidor_propuestas as prop
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_radio_fuentes import mini  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def test_memorias_fm(mini):  # noqa: F811
    aqui = rd.memorias_fm(41.39, 2.17)
    assert [f["mhz"] for f in aqui["frecuencias"]] == [87.7, 102.8] and all(f["llega"] for f in aqui["frecuencias"])
    pedidas = rd.memorias_fm(41.39, 2.17, ["Catalunya Ràdio", "Radio inventada"])
    assert [f["mhz"] for f in pedidas["frecuencias"]] == [102.8]
    lejos = rd.memorias_fm(41.95, 2.31, ["Catalunya Ràdio"])
    assert lejos["frecuencias"][0]["mhz"] == 101.4 and lejos["frecuencias"][0]["llega"] is False
    csv = rd.chirp_fm_csv(pedidas["frecuencias"] + [{"mhz": 87.6, "rds": "INTER", "radio": "France Inter"}])
    filas = csv.strip().split("\r\n")
    assert filas[0].startswith("Location,Name,Frequency,Duplex") and len(filas) == 3
    assert filas[1].split(",")[1:5] == ["CATALUNY", "102.800000", "off", "0.000000"] and ",WFM," in filas[1]
    assert filas[2].split(",")[1] == "INTER"
    assert rd._nombre_canal({"mhz": 88.1, "radio": "FM local"}) == "L 88.1"


def test_alias_rne(monkeypatch):
    monkeypatch.setattr(rd, "_nombres", lambda: {"rne": "RNE", "rac1": "RAC1"})
    assert rd.coincidencias("Radio Nacional de España") == ["rne"] and rd.coincidencias("RTVE") == ["rne"]


def test_ruta_compacta(mini):  # noqa: F811
    r = rd.compactar(rd.sintonizar([(41.3, 2.0), (41.95, 2.3)], "Catalunya Ràdio", 10))
    assert "tramos" not in r and r["puntos"][0][2] == 102.8 and len(r["puntos"][0]) == 3 and r["cambios"]
    assert rd.compactar({"encontrada": False, "tramos": []}) == {"encontrada": False, "tramos": []}


def test_api_memorias_y_compacto(cli, mini):  # noqa: F811
    j = cli.get("/api/radiodifusion/memorias", params={"lat": 41.39, "lon": 2.17}).json()
    assert j["total"] == 2
    r = cli.get("/api/radiodifusion/memorias", params={"lat": 41.39, "lon": 2.17, "radios": "RAC1", "formato": "chirp"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv") and "87.700000" in r.text
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_favoritos WHERE sub = 'qa'")
    assert cli.get("/api/radiodifusion/memorias", params={"lat": 41.39, "lon": 2.17, "favoritas": "true"}).status_code == 404
    cli.post("/api/radio/favoritos", json={"tipo": "radio", "ref": "Catalunya Ràdio"})
    f = cli.get("/api/radiodifusion/memorias", params={"lat": 41.39, "lon": 2.17, "favoritas": "true"}).json()
    assert [x["mhz"] for x in f["frecuencias"]] == [102.8]
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_favoritos WHERE sub = 'qa'")
    c = cli.post("/api/radiodifusion/ruta", json={"coords": [[41.3, 2.0], [41.95, 2.3]], "radio": "Catalunya Ràdio", "compacto": True}).json()
    assert "puntos" in c and "tramos" not in c


def test_revision_y_aviso(cli, monkeypatch):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("DELETE FROM repetidor_propuestas WHERE sub = 'qa'")
        con.execute("DELETE FROM repeaters WHERE callsign = 'EA3PRZ'")
        con.execute("DELETE FROM push_subs WHERE endpoint = 'https://web.push.apple.com/qa-prop'")
        con.execute("INSERT INTO push_subs (endpoint, sub, p256dh, auth) VALUES ('https://web.push.apple.com/qa-prop', 'qa', 'clave-p256dh', 'clave-auth')")
    monkeypatch.setenv("MG_ADMIN_SUBS", "otra")
    pid = cli.post("/api/repetidores/propuestas", json={"accion": "nuevo", "datos": {"callsign": "EA3PRZ", "freq_mhz": 145.6, "lat": 41.5, "lon": 2.1}}).json()["id"]
    m = cli.get("/api/repetidores/propuestas/mias").json()
    assert m["revisor"] is False
    assert cli.get("/api/repetidores/propuestas/revision").status_code == 403
    assert cli.post(f"/api/repetidores/propuestas/revision/{pid}", json={"aprobar": True}).status_code == 403
    monkeypatch.setenv("MG_ADMIN_SUBS", "otra, qa")
    assert cli.get("/api/repetidores/propuestas/mias").json()["revisor"] is True
    assert any(p["id"] == pid for p in cli.get("/api/repetidores/propuestas/revision").json()["propuestas"])
    antes = cli.get("/api/repetidores/propuestas/mias", params={"desde": "2100-01-01T00:00:00+00:00"}).json()["propuestas"]
    assert antes == []
    r = cli.post(f"/api/repetidores/propuestas/revision/{pid}", json={"aprobar": True, "nota": "Comprobado"}).json()
    assert r["estado"] == "aprobada" and r["repetidor"]
    nuevas = cli.get("/api/repetidores/propuestas/mias", params={"desde": "2000-01-01T00:00:00+00:00"}).json()["propuestas"]
    assert [p["id"] for p in nuevas] == [pid]
    with db.pool().connection() as con:
        cola = con.execute("SELECT titulo, cuerpo FROM push_cola WHERE endpoint = 'https://web.push.apple.com/qa-prop'").fetchall()
        con.execute("DELETE FROM push_subs WHERE endpoint = 'https://web.push.apple.com/qa-prop'")
        con.execute("DELETE FROM repeaters WHERE callsign = 'EA3PRZ'")
    assert cola and cola[0]["titulo"].endswith("aprobada") and "EA3PRZ" in cola[0]["cuerpo"] and "Comprobado" in cola[0]["cuerpo"]
    prop.borrar_de("qa")


async def test_mcp(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"review_repeater_proposals", "resolve_repeater_proposal", "fm_radio_memories"} <= nombres
    await mcp_server.fm_radio_memories(lat=41.5, lon=2.1, stations=["RAC1", "Catalunya Ràdio"])
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/memorias" and api_simulada.vistas[-1].url.params["radios"] == "RAC1,Catalunya Ràdio"
    await mcp_server.review_repeater_proposals(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/repetidores/propuestas/revision"
    await mcp_server.resolve_repeater_proposal(ctx=_ctx("sub-ana"), proposal_id=5, approve=False, note="Duplicado")
    assert api_simulada.vistas[-1].url.path == "/api/repetidores/propuestas/revision/5"
    await mcp_server.radio_station_along_route(coords=[[41.5, 2.0], [41.9, 2.3]], station="RAC1", compact=True)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/ruta"


async def test_asistente(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("json") or kw.get("params")))
        if path == "/api/radiodifusion/memorias":
            return {"frecuencias": [{"mhz": 87.7}] * 50, "total": 50, "nota": "x"}
        if path == "/api/repetidores/propuestas/revision":
            return {"propuestas": [{"id": 3}] * 20}
        if path in ("/api/repetidores/propuestas/mias", "/api/radiodifusion/nombres/mias"):
            return {"propuestas": [], "revisor": False}
        if path == "/api/radiodifusion/nombres/revision":
            return {"propuestas": [{"id": 8, "nombre": "RAC1", "mhz": 87.7}]}
        return {"id": 3, "estado": "rechazada"}

    async def res(env, q):
        return {"name": "Sabadell", "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="qa")
    r = await at.ejecutar(env, "memorias_fm", {"lugar": "Sabadell", "emisoras": "RAC1, iCat"})
    assert r["ok"] and len(r["resultado"]["frecuencias"]) == 40 and llamadas[-1][3]["radios"] == "RAC1, iCat" and llamadas[-1][2] is False
    r = await at.ejecutar(env, "memorias_fm", {"lugar": "Sabadell", "favoritas": "sí"})
    assert r["ok"] and llamadas[-1][2] is True and llamadas[-1][3]["favoritas"] == "true"
    r = await at.ejecutar(env, "mis_propuestas", {})
    assert r["ok"] and [x[1] for x in llamadas[-2:]] == ["/api/repetidores/propuestas/mias", "/api/radiodifusion/nombres/mias"]
    r = await at.ejecutar(env, "revisar_propuestas", {})
    assert r["ok"] and r["resultado"]["pendientes"] == 21 and len(r["resultado"]["propuestas"]) == 15
    assert r["resultado"]["nombres_emisoras"][0]["id"] == "n8"
    r = await at.ejecutar(env, "revisar_propuestas", {"id": "3", "aprobar": "no", "nota": "Duplicado"})
    assert r["ok"] and llamadas[-1][1] == "/api/repetidores/propuestas/revision/3" and llamadas[-1][3]["aprobar"] is False
    r = await at.ejecutar(env, "revisar_propuestas", {"id": "3", "aprobar": "quizá"})
    assert not r["ok"]
    assert all(k in at.catalogo_texto() for k in ("memorias_fm", "mis_propuestas", "revisar_propuestas"))
