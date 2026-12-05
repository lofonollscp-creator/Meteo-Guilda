"""Paquete K: mapa de coberturas de repetidores, estado en BrandMeister, perfil de enlace y calculadoras (API, MCP y asistente)."""
from datetime import datetime, timezone

import pytest

from meteoguilda import mcp_server, radio, radio_calc, radio_dmr
from meteoguilda import assistant_tools as at
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401


def test_basicos():
    assert radio_calc.fspl_db(10, 145) == pytest.approx(95.67, abs=0.05)
    assert radio_calc.w_a_dbm(5) == pytest.approx(36.99, abs=0.01) and radio_calc.dbm_a_w(30) == pytest.approx(1.0)
    assert radio_calc.horizonte_km(10) == pytest.approx(13.03, abs=0.05)
    assert radio_calc.difraccion_db(-1) == 0 and radio_calc.difraccion_db(0) == pytest.approx(6.03, abs=0.05)
    assert radio_calc.difraccion_db(2) > radio_calc.difraccion_db(1) > 10
    assert radio_calc.fresnel_m(5, 5, 145) == pytest.approx(71.9, abs=0.2) and radio_calc.fresnel_m(0, 10, 145) == 0


def test_cable_interpola():
    assert radio_calc.cable_db("RG-213", 10, 145) == pytest.approx(0.85)
    a, b = radio_calc.cable_db("rg213", 10, 300), radio_calc.cable_db("rg213", 10, 435)
    assert 0.85 < a < b == pytest.approx(1.6) and radio_calc.cable_db("cuerda", 10, 145) is None


def test_perfil_llano_y_con_monte():
    d = [float(i) for i in range(11)]
    p = radio_calc.perfil(d, [0.0] * 11, 30, 30, 145)
    centro = p["puntos"][5]
    assert centro["terreno_m"] == pytest.approx(1.5, abs=0.1) and centro["visual_m"] == 30 and centro["fresnel_m"] == pytest.approx(71.9, abs=0.2)
    assert p["linea_de_vista"] and p["fresnel_libre_pct"] < 60 and p["perdida_espacio_libre_db"] == pytest.approx(95.7, abs=0.1)
    b = radio_calc.balance(p, 5, 2.15, 2.15)
    assert b["veredicto"] == "bueno" and b["margen_db"] == pytest.approx(-54.4 + 118 - p["perdida_difraccion_db"], abs=0.3)
    monte = [0.0] * 11
    monte[4] = 200.0
    q = radio_calc.perfil(d, monte, 10, 10, 145)
    assert not q["linea_de_vista"] and q["obstaculo"]["km"] == 4 and q["perdida_difraccion_db"] > 15
    f = radio_calc.frase_enlace(q, radio_calc.balance(q, 5))
    assert "tapa la línea de vista" in f and "4,0 km" in f


def test_calculadoras():
    a = radio_calc.calculadora("antena", {"freq_mhz": "145"})
    assert a["cuarto_onda_cm"] == pytest.approx(49.1, abs=0.1) and a["media_onda_cm"] == pytest.approx(98.2, abs=0.2)
    p = radio_calc.calculadora("potencia", {"w": "50", "ganancia_dbi": "6", "perdidas_db": "2"})
    assert p["dbm"] == pytest.approx(47.0, abs=0.05) and p["pire_dbm"] == pytest.approx(51.0, abs=0.05) and p["pra_w"] < p["pire_w"]
    assert radio_calc.calculadora("potencia", {"dbm": "30"})["w"] == pytest.approx(1.0)
    r = radio_calc.calculadora("roe", {"roe": "2"})
    assert r["reflejada_pct"] == pytest.approx(11.1) and r["perdida_retorno_db"] == pytest.approx(9.5) and r["valoracion"] == "aceptable"
    r = radio_calc.calculadora("roe", {"w_directa": "100", "w_reflejada": "4"})
    assert r["roe"] == pytest.approx(1.5) and r["valoracion"] == "excelente"
    c = radio_calc.calculadora("cable", {"cable": "rg58", "metros": "20", "freq_mhz": "435", "w": "10"})
    assert c["perdida_db"] == pytest.approx(7.0) and c["w_antena"] < 2.1 and "Ecoflex 15" in c["comparar"]
    assert radio_calc.calculadora("horizonte", {"h1_m": "10"})["alcance_km"] > 13
    assert radio_calc.calculadora("espacio_libre", {"km": "10", "freq_mhz": "145"})["perdida_db"] == pytest.approx(95.7, abs=0.1)
    for tipo, q in (("antena", {}), ("roe", {"roe": "0.5"}), ("roe", {"w_directa": "5", "w_reflejada": "9"}), ("nada", {}), ("cable", {"cable": "x", "metros": 1, "freq_mhz": 1})):
        with pytest.raises(ValueError):
            radio_calc.calculadora(tipo, q)


def test_mapa_de_coberturas(monkeypatch):
    filas = [{"id": 1, "callsign": "ED3ZAQ", "name": "Castellar", "mode": "DMR", "band": "70cm", "freq_mhz": 438.525, "shift_khz": -7600,
              "tone_hz": None, "color_code": 1, "dmr_id": 214301, "network": "BrandMeister", "lat": 41.6, "lon": 2.1, "height_m": 45,
              "coverage_geojson": {"type": "Polygon", "coordinates": [[[2.0, 41.5], [2.2, 41.5], [2.2, 41.7], [2.0, 41.5]]]}},
             {"id": 2, "callsign": "ED3YAB", "name": "Montseny", "mode": "DMR", "band": "70cm", "freq_mhz": 438.4, "shift_khz": -7600,
              "tone_hz": None, "color_code": 1, "dmr_id": 214302, "network": "BrandMeister", "lat": 41.8, "lon": 2.4, "height_m": 10,
              "coverage_geojson": None}]
    vistos = {}
    monkeypatch.setattr(radio, "list_repeaters", lambda bb, band, mode, q, lim, cov: vistos.update(mode=mode, cov=cov) or filas)
    m = radio_dmr.mapa((41, 1.5, 42, 3), "dmr")
    assert vistos == {"mode": "DMR", "cov": True} and m["total"] == 2 and m["con_cobertura"] == 1 and m["sin_calcular"] == [2]
    assert m["repetidores"][0]["cobertura"][0] == [41.5, 2.0] and m["repetidores"][1]["cobertura"] is None
    radio_dmr.mapa((41, 1.5, 42, 3), "todos")
    assert vistos["mode"] is None
    radio_dmr._cola.clear()
    assert radio_dmr.encolar([2, 3, 2]) == 2 and list(radio_dmr._cola) == [3, 2]


def test_cubren(monkeypatch):
    base = {"name": "x", "mode": "DMR", "band": "70cm", "freq_mhz": 438.5, "shift_khz": -7600, "tone_hz": None, "color_code": 1, "dmr_id": 1,
            "lat": 41.6, "lon": 2.1, "dist_km": 12.345}
    monkeypatch.setattr(radio, "repeaters_near", lambda *a: [{**base, "id": 1, "callsign": "A", "covers_point": True, "has_coverage": True},
                                                            {**base, "id": 2, "callsign": "B", "covers_point": False, "has_coverage": False}])
    r = radio_dmr.cubren(41.5, 2.0)
    assert r["n"] == 1 and r["cubren"][0]["indicativo"] == "A" and r["cubren"][0]["dist_km"] == 12.3 and r["_ids_sin"] == [2]


def test_leer_brandmeister():
    dev = {"id": 214301, "callsign": "ED3ZAQ", "last_seen": "2026-12-05 13:24:48", "lastKnownMaster": 2141, "colorcode": 1, "tx": "438.5250",
           "rx": "430.9250", "hardware": "RD985", "pep": 10, "agl": 45}
    tgs = [{"talkgroup": "21460", "slot": "2", "repeaterid": "214301"}, {"talkgroup": "2143", "slot": "2"}, {"talkgroup": "21469", "slot": "1"}]
    r = radio_dmr.leer_bm(dev, tgs, {"2143": "Regional EA3"}, datetime(2026, 12, 5, 13, 30, tzinfo=timezone.utc))
    assert r["en_linea"] and r["hace_min"] == 5 and r["master"] == 2141
    assert [(g["slot"], g["tg"]) for g in r["grupos_estaticos"]] == [(1, 21469), (2, 2143), (2, 21460)]
    assert r["grupos_estaticos"][1]["nombre"] == "Regional EA3" and r["enlace"].endswith("id=214301")
    r = radio_dmr.leer_bm(dev, [], {}, datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc))
    assert not r["en_linea"] and r["hace_min"] == 95
    assert radio_dmr.leer_bm({"id": 1}, None, {})["en_linea"] is False


async def test_mcp_radio(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"repeater_coverage_at", "repeater_coverage_map", "brandmeister_status", "radio_link_profile", "radio_calculator"} <= nombres
    await mcp_server.repeater_coverage_at(lat=41.5, lon=2.1)
    assert api_simulada.vistas[-1].url.path == "/api/radio/cobertura/punto" and "banda" not in api_simulada.vistas[-1].url.params
    await mcp_server.repeater_coverage_map(south=41, west=1.5, north=42, east=3)
    assert api_simulada.vistas[-1].url.params["bbox"] == "41,1.5,42,3"
    await mcp_server.brandmeister_status(repeater_id=7)
    assert api_simulada.vistas[-1].url.path == "/api/repeaters/7/brandmeister"
    await mcp_server.radio_link_profile(lat1=41.5, lon1=2.1, lat2=41.6, lon2=2.2)
    assert api_simulada.vistas[-1].url.path == "/api/radio/enlace" and api_simulada.vistas[-1].url.params["freq_mhz"] == "145"
    await mcp_server.radio_calculator(kind="roe", roe=2)
    assert api_simulada.vistas[-1].url.params["tipo"] == "roe" and api_simulada.vistas[-1].url.params["roe"] == "2"


async def test_asistente_radio(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((path, kw.get("params")))
        if path == "/api/repeaters":
            return [{"id": 7, "callsign": "ED3ZAQ", "dmr_id": 214301, "lat": 41.63, "lon": 2.10, "height_m": 45, "freq_mhz": 438.525,
                     "city": "Castellar", "name": "Castellar"}]
        if path == "/api/radio/enlace":
            return {"distancia_km": 12.0, "frase": "…", "puntos": [1, 2, 3], "veredicto": "bueno"}
        if path == "/api/radio/cobertura/punto":
            return {"cubren": [{"indicativo": f"R{i}"} for i in range(20)], "n": 20}
        return {"ok": path}

    async def res(env, q):
        return {"name": q or "Sabadell", "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub=None)
    r = await at.ejecutar(env, "enlace_radio", {"lugar": "Sabadell", "repetidor": "ed3zaq"})
    assert r["ok"] and "puntos" not in r["resultado"] and r["resultado"]["destino"].startswith("ED3ZAQ")
    prm = llamadas[-1][1]
    assert prm["h2"] == 45 and prm["freq_mhz"] == 438.525 and prm["h1"] == 1.5
    r = await at.ejecutar(env, "enlace_radio", {"lugar": "Sabadell", "destino": "Montserrat", "freq_mhz": 433})
    assert r["ok"] and r["lugar"] == "Sabadell → Montserrat" and llamadas[-1][1]["freq_mhz"] == 433
    r = await at.ejecutar(env, "repetidor_bm", {"indicativo": "ED3ZAQ"})
    assert r["ok"] and llamadas[-1][0] == "/api/repeaters/7/brandmeister"
    r = await at.ejecutar(env, "calculadora_radio", {"tipo": "antena", "freq_mhz": 145})
    assert r["ok"] and llamadas[-1] == ("/api/radio/calculadora", {"tipo": "antena", "freq_mhz": "145"})
    r = await at.ejecutar(env, "cobertura_radio", {"lugar": "Sabadell"})
    assert r["ok"] and len(r["resultado"]["cubren"]) == 12 and llamadas[-1][1]["modo"] == "DMR"
    texto = at.catalogo_texto()
    assert all(x in texto for x in ("cobertura_radio", "enlace_radio", "calculadora_radio", "repetidor_bm"))
