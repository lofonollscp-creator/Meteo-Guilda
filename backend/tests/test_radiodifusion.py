"""Paquete L: radio FM y DAB+ (España y Francia), cobertura estimada y bloques DAB+ (API, MCP y asistente)."""
import pytest

from meteoguilda import mcp_server, radiodifusion as rd
from meteoguilda import assistant_tools as at
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401


@pytest.fixture
def sin_bd(monkeypatch):
    monkeypatch.setattr(rd, "_cob", {})
    rd._cola.clear()


def test_datos_cargan():
    d = rd.datos()
    ss = d["sitios"]
    assert len(ss) > 4000 and {s["pais"] for s in ss} == {"ES", "FR"}
    col = next(s for s in ss if s["pais"] == "ES" and any(e.get("nombre") == "Catalunya Ràdio" and e["mhz"] == 102.8 for e in s.get("emisoras", [])))
    assert abs(col["lat"] - 41.417) < 0.01 and any(e["red"] == "local" for e in col["emisoras"]) and any(e["red"] == "rne" for e in col["emisoras"])
    assert all(87.5 <= e["mhz"] <= 108 for s in ss for e in s.get("emisoras", []))
    assert any(s["pais"] == "FR" and s.get("n_dab") for s in ss) and len({s["id"] for s in ss}) == len(ss)


def test_alcance():
    assert rd.alcance_km({"emisoras": [{"erp_kw": 10}]}) == pytest.approx(44.5, abs=0.1)
    assert rd.alcance_km({"emisoras": [{"erp_kw": 0.001}]}) == 15 and rd.alcance_km({"emisoras": [{"erp_kw": 1e6}]}) == 100
    assert rd.alcance_km({"pais": "FR", "operador": "TDF", "emisoras": []}) == 60
    assert rd.alcance_km({"pais": "FR", "operador": "Site privé", "n_fm": 1, "emisoras": []}) == 30


def test_dentro():
    cuadro = [[41, 2], [41, 3], [42, 3], [42, 2], [41, 2]]
    assert rd.dentro(41.5, 2.5, cuadro) and not rd.dentro(42.5, 2.5, cuadro) and not rd.dentro(41.5, 3.5, cuadro)


def test_mapa_y_punto(sin_bd):
    m = rd.mapa((41.2, 1.9, 41.6, 2.4), "fm")
    assert m["total"] > 3 and m["con_cobertura"] == 0 and m["sin_calcular"] >= 1 and "Andorra" not in m["nota"]
    sid = m["sitios"][0]["id"]
    rd.coberturas()[sid] = {"anillo": [[41.0, 1.5], [41.0, 2.8], [41.8, 2.8], [41.8, 1.5], [41.0, 1.5]], "radio_km": 40}
    p = rd.punto(41.39, 2.17, mhz=m["sitios"][0]["emisoras"][0]["mhz"])
    assert p["llegan"][0]["id"] == sid and p["frecuencias"] and p["cercanos"][0]["dist_km"] < 20
    assert p["en_esa_frecuencia"] and all(len(x["emisoras"]) >= 1 for x in p["en_esa_frecuencia"])
    fr = rd.mapa((43.0, 1.0, 44.0, 2.0), "todos")
    assert fr["total"] > 5 and all(s["pais"] == "FR" for s in fr["sitios"]) and "ANFR" in fr["nota"]
    assert "Andorra" in rd.mapa((42.3, 1.2, 42.8, 1.9), "fm")["nota"]
    assert rd.encolar(["a", "b", "a"]) == 2


def test_dab():
    bcn = rd.dab(41.39, 2.17)
    assert bcn["pais"] == "ES" and [b["bloque"] for b in bcn["bloques"]] == ["11B", "10A", "8A"] and bcn["bloques"][0]["mhz"] == 218.64
    assert [b["bloque"] for b in rd.dab(40.42, -3.70)["bloques"]] == ["11B", "9D", "8A"]
    assert [b["bloque"] for b in rd.dab(39.57, 2.65)["bloques"]] == ["11B", "9D", "8B"]          # Mallorca
    assert [b["bloque"] for b in rd.dab(28.12, -15.43)["bloques"]] == ["11D", "9C", "8A"]        # Gran Canaria
    assert rd.dab(42.51, 1.53)["pais"] == "AD"
    assert rd.dab(43.60, 1.44)["pais"] == "FR"


def test_resumen_y_sitio(sin_bd):
    r = rd.resumen()
    assert r["espana"]["sitios"] > 1000 and r["francia"]["sitios_fm"] > 3000 and r["andorra"]
    sid = rd.datos()["sitios"][0]["id"]
    assert rd.sitio(sid)["id"] == sid and rd.sitio("nada") is None


async def test_rellenar(monkeypatch, sin_bd):
    hechos = []

    async def calc(http, sid):
        hechos.append(sid)
        rd.coberturas()[sid] = {"anillo": [], "radio_km": 1}
        return {"id": sid}
    monkeypatch.setattr(rd, "calcular", calc)
    monkeypatch.setattr(rd, "PAUSA_S", 0)
    rd.encolar(["fr:43.604,1.444"])
    assert await rd.rellenar(None, 3) == 3 and hechos[0] == "fr:43.604,1.444" and hechos[1].startswith(("es:", "rne:"))


async def test_mcp(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"broadcast_radio_at", "broadcast_radio_map", "dab_blocks"} <= nombres
    await mcp_server.broadcast_radio_at(lat=41.4, lon=2.2)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/punto" and "mhz" not in api_simulada.vistas[-1].url.params
    await mcp_server.broadcast_radio_map(south=41, west=1.5, north=42, east=3, kind="dab")
    assert api_simulada.vistas[-1].url.params["bbox"] == "41,1.5,42,3" and api_simulada.vistas[-1].url.params["tipo"] == "dab"
    await mcp_server.dab_blocks(lat=41.4, lon=2.2)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/dab"


async def test_asistente(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((path, kw.get("params")))
        if path == "/api/radiodifusion/punto":
            return {"llegan": [{"nombre": f"C{i}", "pais": "ES", "dist_km": i, "emisoras": [], "id": i} for i in range(12)],
                    "cercanos": [], "frecuencias": [{"mhz": 93.0}]}
        return {"pais": "ES", "bloques": []}

    async def res(env, q):
        return {"name": q or "Barcelona", "lat": 41.39, "lon": 2.17}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub=None)
    r = await at.ejecutar(env, "radio_fm", {"lugar": "Barcelona", "mhz": "93,0"})
    assert r["ok"] and len(r["resultado"]["llegan"]) == 8 and "id" not in r["resultado"]["llegan"][0] and llamadas[-1][1]["mhz"] == "93.0"
    r = await at.ejecutar(env, "radio_dab", {"lugar": "Barcelona"})
    assert r["ok"] and llamadas[-1][0] == "/api/radiodifusion/dab"
    assert "radio_fm" in at.catalogo_texto() and "radio_dab" in at.catalogo_texto()
