"""Paquete P: memorias para la emisora (CHIRP y CSV), radio por el camino y favoritos de radio (API, MCP y asistente)."""
import csv
import io

from meteoguilda import db, mcp_server, radio, radio_practica as rp, radiodifusion
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

REP = {"id": 7, "callsign": "ED3ZAQ", "name": "Castellar", "mode": "FM", "band": "2m", "freq_mhz": 145.6, "shift_khz": -600, "tone_hz": 77.0,
       "color_code": None, "network": None, "city": "Castellar", "lat": 41.6, "lon": 2.1, "dist_km": 12.34}


def test_chirp_y_csv():
    dmr = {**REP, "id": 8, "callsign": "ED3YAB", "mode": "DMR", "freq_mhz": 438.4, "shift_khz": -7600, "tone_hz": None, "color_code": 1}
    filas = list(csv.reader(io.StringIO(rp.chirp_csv([REP, dmr]))))
    assert filas[0] == rp.CHIRP_COLS and len(filas) == 2                     # CHIRP: solo el analógico
    r = dict(zip(filas[0], filas[1]))
    assert r["Frequency"] == "145.600000" and r["Duplex"] == "-" and r["Offset"] == "0.600000" and r["Tone"] == "Tone" and r["rToneFreq"] == "77.0"
    assert r["Name"] == "ED3ZAQ" and r["TStep"] == "5.00"
    g = list(csv.reader(io.StringIO(rp.general_csv([REP, dmr]))))
    assert len(g) == 3 and g[2][3] == "430.80000" and g[2][7] == "1" and g[1][13] == "12.3"


def test_muestras_y_resumen():
    ms = rp.muestras([(41.0, 2.0), (41.0, 2.6)], 5)
    assert ms[0][0] == 0 and abs(ms[-1][0] - 50.3) < 0.5 and len(ms) == 12 and abs(ms[1][2] - 2.0596) < 0.002
    tramos = [{"km": k, "n_repetidores": n, "repetidores": [{"id": 1, "indicativo": "A"}] * min(n, 1)} for k, n in ((0, 1), (5, 0), (10, 0), (15, 1), (20, 0))]
    r = rp.resumir_tramos(tramos, 5)
    assert r["cobertura_pct"] == 40 and r["huecos"] == [{"desde_km": 5, "hasta_km": 15}, {"desde_km": 20, "hasta_km": 20}]
    assert r["mejores"][0]["km_cubiertos"] == 10


def test_radio_por_ruta(monkeypatch):
    def cerca(la, lo, km, m, b, lim):
        return [{**REP, "covers_point": lo < 2.3, "has_coverage": True}, {**REP, "id": 9, "covers_point": False, "has_coverage": False}]
    monkeypatch.setattr(radio, "repeaters_near", cerca)
    monkeypatch.setattr(radiodifusion, "punto", lambda la, lo: {"frecuencias": [{"mhz": 93.0}]})
    r = rp.radio_por_ruta([(41.0, 2.0), (41.0, 2.6)], "FM", None, 10)
    assert r["tramos"][0]["n_repetidores"] == 1 and r["tramos"][-1]["n_repetidores"] == 0 and r["tramos"][0]["fm"] == 1
    assert 0 < r["cobertura_pct"] < 100 and r["huecos"] and r["mejores"][0]["indicativo"] == "ED3ZAQ" and r["sin_calcular"] == 1


def test_favoritos(cli):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_favoritos WHERE sub = 'qa'")
    rid = radio.upsert_repeater({"name": "Prueba P", "callsign": "EA3PRU", "band": "2m", "freq_mhz": 145.7375, "shift_khz": -600, "tone_hz": None,
                                 "mode": "FM", "height_m": 10, "range_km": 40, "lat": 41.5, "lon": 2.0, "source": "test"})
    r = cli.post("/api/radio/favoritos", json={"tipo": "repetidor", "ref": str(rid), "nombre": "EA3PRU"})
    assert r.status_code == 200, r.text
    assert cli.post("/api/radio/favoritos", json={"tipo": "repetidor", "ref": "99999999"}).status_code == 404
    assert cli.post("/api/radio/favoritos", json={"tipo": "emisora", "ref": "nada"}).status_code == 404
    lista = cli.get("/api/radio/favoritos").json()["favoritos"]
    assert lista[0]["repetidor"]["indicativo"] == "EA3PRU" and lista[0]["repetidor"]["tx_mhz"] == 145.1375
    assert cli.delete(f"/api/radio/favoritos/{lista[0]['id']}").status_code == 204
    assert cli.delete(f"/api/radio/favoritos/{lista[0]['id']}").status_code == 404
    m = cli.get("/api/radio/memorias", params={"lat": 41.5, "lon": 2.0, "km": 5, "formato": "chirp"})
    assert m.status_code == 200 and m.headers["content-type"].startswith("text/csv") and "EA3PRU" in m.text
    j = cli.post("/api/radio/memorias/ruta", json={"coords": [[41.5, 2.0], [41.6, 2.1]], "formato": "json"})
    assert j.status_code == 200 and "repetidores" in j.json()
    assert cli.post("/api/radio/ruta", json={"coords": [[41.5, 2.0]]}).status_code == 422


async def test_mcp(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"radio_memories", "radio_along_route", "radio_route_memories", "radio_favorites", "add_radio_favorite"} <= nombres
    await mcp_server.radio_memories(lat=41.5, lon=2.1, format="chirp")
    assert api_simulada.vistas[-1].url.path == "/api/radio/memorias" and api_simulada.vistas[-1].url.params["formato"] == "chirp"
    await mcp_server.radio_along_route(coords=[[41.5, 2.0], [41.6, 2.1]])
    assert api_simulada.vistas[-1].url.path == "/api/radio/ruta"


async def test_asistente(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("json") or kw.get("params")))
        if path == "/api/radio/memorias":
            return {"repetidores": [{"indicativo": f"R{i}"} for i in range(50)], "nota": "x"}
        if path == "/api/repeaters":
            return [{"id": 7, "callsign": "ED3ZAQ", "freq_mhz": 145.6}]
        if path == "/api/radio/ruta":
            return {"distancia_km": 20, "cobertura_pct": 80, "huecos": [], "mejores": [], "tramos": [1, 2]}
        return {"favoritos": [], "id": 1}

    async def res(env, q):
        return {"name": q or "Sabadell", "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="qa")
    r = await at.ejecutar(env, "memorias_radio", {"lugar": "Sabadell", "km": "20"})
    assert r["ok"] and len(r["resultado"]["repetidores"]) == 30 and llamadas[-1][3]["km"] == 20
    r = await at.ejecutar(env, "radio_ruta", {"desde": "Sabadell", "hasta": "Vic"})
    assert r["ok"] and "tramos" not in r["resultado"] and r["resultado"]["cobertura_pct"] == 80 and llamadas[-1][3]["coords"]
    r = await at.ejecutar(env, "favoritos_radio", {"accion": "anadir", "indicativo": "ed3zaq"})
    assert r["ok"] and llamadas[-1][1] == "/api/radio/favoritos" and llamadas[-1][2] and llamadas[-1][3]["ref"] == "7"
    r = await at.ejecutar(env, "favoritos_radio", {})
    assert r["ok"] and llamadas[-1][0] == "GET"
