"""Paquete R (dic-2026): más fuentes de radio (EA1KN, RepeaterBook, Arcom, FM autonómica y municipal), propuestas de repetidores
de la comunidad, buscar una radio por su nombre y «sintoniza por el camino» (API, MCP y asistente)."""
import pytest

from meteoguilda import assistant_tools as at
from meteoguilda import db, mcp_server, radio, radio_practica as rp, radiodifusion as rd, repeater_sources as rs
from meteoguilda import repetidor_propuestas as prop
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

CUADRO = [[41.0, 1.5], [41.0, 2.8], [41.8, 2.8], [41.8, 1.5], [41.0, 1.5]]
SITIOS = [
    {"id": "es:41.400,2.100", "pais": "ES", "lat": 41.4, "lon": 2.1, "ubic": "exacta", "nombre": "Collserola",
     "emisoras": [{"mhz": 102.8, "red": "ccma", "nombre": "Catalunya Ràdio", "erp_kw": 50}, {"mhz": 87.7, "red": "rac", "nombre": "RAC1"}]},
    {"id": "es:41.900,2.300", "pais": "ES", "lat": 41.9, "lon": 2.3, "ubic": "exacta", "nombre": "Vic",
     "emisoras": [{"mhz": 101.4, "red": "ccma", "nombre": "Catalunya Ràdio", "erp_kw": 5}]},
    {"id": "fr:42.700,2.900", "pais": "FR", "lat": 42.7, "lon": 2.9, "ubic": "exacta", "nombre": "Perpignan - Pic Neulos",
     "emisoras": [{"mhz": 87.6, "red": "fr", "nombre": "France Inter", "erp_kw": 10, "rds": "INTER"}],
     "dab": [{"bloque": "11A", "radios": ["France Inter", "FIP"], "erp_kw": 5}], "erp_az": [10.0] * 18 + [0.1] * 18},
]


@pytest.fixture
def mini(monkeypatch):
    monkeypatch.setattr(rd, "datos", lambda: {"version": "t", "fuentes": {}, "sitios": SITIOS})
    for f in (rd._indice, rd._nombres):
        f.cache_clear()
    monkeypatch.setattr(rd, "coberturas", lambda: {"es:41.400,2.100": {"anillo": CUADRO, "radio_km": 40}})
    monkeypatch.setattr(rd, "encolar", lambda ids: len(ids))
    yield
    for f in (rd._indice, rd._nombres):
        f.cache_clear()


def test_localizador_y_ea1kn():
    assert rs.locator_latlon("JN11CL") == pytest.approx((41.4792, 2.2083), abs=1e-3)
    assert rs.locator_latlon("jn11") == (41.5, 3.0) and rs.locator_latlon("XX99") is None and rs.locator_latlon("") is None
    ek = rs.ea1kn()
    assert len(ek) > 150 and all(r["source"].startswith("EA1KN") and r["precision_km"] == 3.0 for r in ek)
    assert all(r["band"] and r["mode"] == "FM" for r in ek) and sum(r["band"] in ("2m", "70cm") for r in ek) > 150


def test_repeaterbook_y_merge():
    fila = {"Callsign": "ed3zaq", "Frequency": "145.6000", "Input Freq": "145.0000", "PL": "77.0", "Lat": "41.6", "Long": "2.1",
            "Nearest City": "Castellar", "FM Analog": "Yes", "Operational Status": "On-Air", "Use": "OPEN"}
    r = rs.norm_rb(fila)
    assert r["callsign"] == "ED3ZAQ" and r["shift_khz"] == -600 and r["tone_hz"] == 77.0 and r["source"].startswith("RepeaterBook")
    assert rs.norm_rb({**fila, "Operational Status": "Off-Air"}) is None and rs.norm_rb({**fila, "Use": "PRIVATE"}) is None
    assert rs.norm_rb({**fila, "DMR": "Yes", "FM Analog": "No", "DMR Color Code": "1"})["mode"] == "DMR"
    base = {**r, "tone_hz": None, "source": "BrandMeister"}
    ek = {**r, "freq_mhz": 145.6075, "tone_hz": 88.5, "source": "EA1KN", "precision_km": 3.0}
    otro = {**r, "callsign": "ED3ZZZ", "source": "EA1KN"}
    m = rs.merge([base], [ek], [otro])
    assert len(m) == 2 and m[0]["source"].startswith("BrandMeister") and m[0]["tone_hz"] == 88.5


def test_alcance_por_rumbo_y_firma():
    fr = SITIOS[2]
    assert rd.alcance_rumbo(fr, 90) > rd.alcance_rumbo(fr, 270) == 15
    assert rd.alcance_rumbo(SITIOS[0], 123) == rd.alcance_km(SITIOS[0])
    assert rd.firma(fr) != rd.firma({**fr, "erp_az": [1.0] * 36}) and rd.firma(SITIOS[0]) == rd.firma(dict(SITIOS[0]))


def test_buscar(mini):
    assert rd.coincidencias("catalunya radio") == ["catalunyaradio"] and rd.coincidencias("rac") == ["rac1"]
    assert rd.coincidencias("zzz") == []
    b = rd.buscar("Catalunya Ràdio", 41.39, 2.17)
    r = b["radios"][0]
    assert r["radio"] == "Catalunya Ràdio" and r["llega_aqui"] and r["fm"][0]["mhz"] == 102.8 and r["fm"][0]["llega"]
    assert [x["mhz"] for x in r["fm"]] == [102.8, 101.4]
    fi = rd.buscar("france inter", 42.6, 2.8)["radios"][0]
    assert fi["fm"][0]["rds"] == "INTER" and fi["dab"][0]["bloque"] == "11A" and fi["dab"][0]["mhz"] == rd.BLOQUE_MHZ["11A"]
    assert rd.buscar("france inter", 41.39, 2.17, km_max=50)["radios"] == []


def test_sintonizar(mini):
    r = rd.sintonizar([(41.3, 2.0), (41.95, 2.3)], "Catalunya Ràdio", 10)
    assert r["encontrada"] and r["radio"] == "Catalunya Ràdio" and 0 < r["cobertura_pct"] <= 100
    assert r["cambios"][0]["mhz"] == 102.8 and r["sin_calcular"] == 1
    # Vic aún sin cobertura calculada: el final del camino va con la estimación provisional (marcada)
    assert r["cambios"][-1]["mhz"] == 101.4 and r["tramos"][-1]["estimado"] and not r["tramos"][0]["estimado"] and r["estimado_pct"] > 0
    assert rd.sintonizar([(41.3, 2.0), (41.4, 2.1)], "nada de nada")["encontrada"] is False
    t = rd.sintonizar([(41.3, 2.0), (41.4, 2.1)], None, 5)
    assert {x["radio"] for x in t["radios"]} == {"Catalunya Ràdio", "RAC1"} and t["radios"][0]["pct_ruta"] == 100


def test_api_buscar_y_ruta(cli, mini):  # noqa: F811
    j = cli.get("/api/radiodifusion/buscar", params={"q": "rac1", "lat": 41.39, "lon": 2.17}).json()
    assert j["radios"][0]["fm"][0]["mhz"] == 87.7
    assert cli.get("/api/radiodifusion/buscar", params={"q": "r"}).status_code == 422
    r = cli.post("/api/radiodifusion/ruta", json={"coords": [[41.3, 2.0], [41.95, 2.3]], "radio": "Catalunya Ràdio"})
    assert r.status_code == 200, r.text
    assert r.json()["cambios"][0]["mhz"] == 102.8
    assert cli.post("/api/radiodifusion/ruta", json={"coords": [[41.3, 2.0]]}).status_code == 422


def test_favorita_radio(cli, mini):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_favoritos WHERE sub = 'qa'")
    assert cli.post("/api/radio/favoritos", json={"tipo": "radio", "ref": "Radio que no existe"}).status_code == 404
    assert cli.post("/api/radio/favoritos", json={"tipo": "radio", "ref": "RAC1"}).status_code == 200
    f = cli.get("/api/radio/favoritos", params={"lat": 41.39, "lon": 2.17}).json()["favoritos"]
    assert f[0]["tipo"] == "radio" and f[0]["radio"]["fm"][0]["mhz"] == 87.7
    cli.delete(f"/api/radio/favoritos/{f[0]['id']}")


def test_propuestas(cli, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MG_ADMIN_TOKEN", "admin-de-prueba")
    adm = {"x-admin-token": "admin-de-prueba"}
    with db.pool().connection() as con:
        con.execute("DELETE FROM repetidor_propuestas WHERE sub = 'qa'")
        con.execute("DELETE FROM repeaters WHERE callsign IN ('EA3PRX', 'EA3PRY')")
    assert cli.post("/api/repetidores/propuestas", json={"accion": "nuevo", "datos": {"callsign": "EA3PRX"}}).status_code == 422
    assert cli.post("/api/repetidores/propuestas", json={"accion": "baja"}).status_code == 422
    r = cli.post("/api/repetidores/propuestas", json={"accion": "nuevo", "comentario": "Lo uso cada semana",
                                                       "datos": {"callsign": "ea3prx", "freq_mhz": 145.6375, "shift_khz": -600,
                                                                 "tone_hz": 77, "locator": "JN11CL", "city": "Sabadell"}})
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    assert cli.get("/api/repetidores/propuestas/mias").json()["propuestas"][0]["estado"] == "pendiente"
    assert cli.get("/api/admin/repetidores/propuestas").status_code == 403
    assert any(p["id"] == pid for p in cli.get("/api/admin/repetidores/propuestas", headers=adm).json()["propuestas"])
    ok = cli.post(f"/api/admin/repetidores/propuestas/{pid}", headers=adm, json={"aprobar": True, "nota": "Gracias"}).json()
    rep = radio.get_repeater(ok["repetidor"], False)
    assert rep["callsign"] == "EA3PRX" and rep["source"] == "Comunidad" and rep["precision_km"] == 3.0 and abs(rep["lat"] - 41.479) < 0.01
    assert cli.post(f"/api/admin/repetidores/propuestas/{pid}", headers=adm, json={"aprobar": False}).status_code == 409
    assert cli.post("/api/admin/repetidores/propuestas/99999999", headers=adm, json={"aprobar": True}).status_code == 404
    b = cli.post("/api/repetidores/propuestas", json={"accion": "baja", "repetidor": ok["repetidor"], "comentario": "Ya no funciona"}).json()
    cli.post(f"/api/admin/repetidores/propuestas/{b['id']}", headers=adm, json={"aprobar": True})
    assert radio.get_repeater(ok["repetidor"], False) is None and ("EA3PRX", 145.6375) in prop.bajas()
    assert prop.borrar_de("qa") == 2 and cli.get("/api/repetidores/propuestas/mias").json()["propuestas"] == []


async def test_mcp(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"find_radio_station", "radio_station_along_route", "propose_repeater", "my_repeater_proposals"} <= nombres
    await mcp_server.find_radio_station(name="RAC1", lat=41.5, lon=2.1)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/buscar" and api_simulada.vistas[-1].url.params["q"] == "RAC1"
    await mcp_server.radio_station_along_route(coords=[[41.5, 2.0], [41.9, 2.3]], station="RAC1")
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/ruta"
    await mcp_server.propose_repeater(ctx=_ctx("sub-ana"), action="nuevo", callsign="EA3PRX", freq_mhz=145.6375, locator="JN11CL")
    assert api_simulada.vistas[-1].url.path == "/api/repetidores/propuestas"
    await mcp_server.my_repeater_proposals(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/repetidores/propuestas/mias"


async def test_asistente(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("json") or kw.get("params")))
        if path == "/api/radiodifusion/buscar":
            return {"radios": [{"radio": "RAC1", "fm": [{"mhz": 87.7}] * 10, "dab": []}] * 6}
        if path == "/api/radiodifusion/ruta":
            return {"radio": "RAC1", "cambios": [], "tramos": [1, 2]}
        if path == "/api/repeaters":
            return [{"id": 7, "callsign": "ED3ZAQ"}]
        return {"id": 1, "estado": "pendiente"}

    async def res(env, q):
        return {"name": "Sabadell", "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="qa")
    r = await at.ejecutar(env, "buscar_radio", {"emisora": "RAC1", "lugar": "Sabadell"})
    assert r["ok"] and len(r["resultado"]["radios"]) == 4 and len(r["resultado"]["radios"][0]["fm"]) == 6 and llamadas[-1][3]["lat"] == 41.55
    r = await at.ejecutar(env, "sintonizar_ruta", {"desde": "Sabadell", "hasta": "Vic", "emisora": "RAC1"})
    assert r["ok"] and "tramos" not in r["resultado"] and llamadas[-1][3]["radio"] == "RAC1"
    r = await at.ejecutar(env, "proponer_repetidor", {"indicativo": "ea3prx", "frecuencia": "145,6375", "localizador": "jn11cl"})
    assert r["ok"] and llamadas[-1][1] == "/api/repetidores/propuestas" and llamadas[-1][3]["datos"]["freq_mhz"] == 145.6375
    r = await at.ejecutar(env, "proponer_repetidor", {"accion": "baja", "indicativo": "ED3ZAQ"})
    assert r["ok"] and llamadas[-1][3]["repetidor"] == 7 and llamadas[-1][3]["accion"] == "baja"
    r = await at.ejecutar(at.Entorno(app=None, http=None, sub=None), "proponer_repetidor", {"indicativo": "X"})
    assert not r["ok"]
    assert rp.FavIn(tipo="radio", ref="RAC1").tipo == "radio"
