"""Precio de la luz por horas (niveles, tramos, bloques baratos) y calculadora de consumo por aparatos (API, MCP y asistente)."""
from datetime import datetime, timezone

import httpx
import pytest

from meteoguilda import consumo_luz as cl
from meteoguilda import db, energia, mcp_server
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

AHORA = datetime(2031, 1, 6, 6, 30, tzinfo=timezone.utc)          # lunes, 07:30 en Madrid


def _lista():
    """Lunes 6/1/2031, 24 h desde las 00 UTC: caras 17–20 UTC, baratas 1–4 UTC (02–05 en Madrid), el resto 0,15."""
    out = []
    for h in range(24):
        p = 0.30 if 17 <= h <= 20 else 0.05 if 1 <= h <= 4 else 0.15
        out.append({"utc": f"2031-01-06T{h:02d}", "eur_kwh": p})
    for h in range(24):
        p = 0.04 if 2 <= h <= 4 else 0.12
        out.append({"utc": f"2031-01-07T{h:02d}", "eur_kwh": p})
    return out


def test_periodos_y_niveles():
    assert energia.periodo_2_0td("2031-01-06T07:00") == "valle" and energia.periodo_2_0td("2031-01-06T09:00") == "llano"
    assert energia.periodo_2_0td("2031-01-06T11:00") == "punta" and energia.periodo_2_0td("2031-01-06T19:00") == "punta"
    assert energia.periodo_2_0td("2031-01-11T12:00") == "valle"                     # sábado
    hs = energia.niveles([{"hora": f"2031-01-06T{h:02d}:00", "eur_kwh": p} for h, p in enumerate([0.1, 0.2, 0.3, 0.1, 0.2, 0.3])])
    assert [x["nivel"] for x in hs] == ["barata", "media", "cara", "barata", "media", "cara"]
    plano = energia.niveles([{"hora": "2031-01-06T10:00", "eur_kwh": 0.15}, {"hora": "2031-01-06T11:00", "eur_kwh": 0.152}, {"hora": "2031-01-06T12:00", "eur_kwh": 0.151}])
    assert {x["nivel"] for x in plano} == {"media"}
    assert energia.niveles([{"hora": "2031-01-06T10:00", "eur_kwh": None}])[0]["nivel"] is None


def test_proximas_tramos_y_bloques():
    px = energia.proximas(_lista(), AHORA)
    hs = px["horas"]
    assert hs[0]["hora"] == "2031-01-06T07:00" and px["ahora"]["eur_kwh"] == 0.15 and len(hs) == 42
    assert all(set(h) >= {"hora", "utc", "eur_kwh", "nivel", "periodo"} for h in hs)
    caras = [h["hora"][11:13] for h in hs if h["hora"].startswith("2031-01-06") and h["nivel"] == "cara"]
    assert caras == ["18", "19", "20", "21"]
    assert px["resumen"]["min"] == {"hora": "2031-01-07T03:00", "eur_kwh": 0.04} and px["resumen"]["max"]["eur_kwh"] == 0.30
    t = px["tramos"]
    assert t[0]["desde"] == "2031-01-06T07:00" and all(a["hasta"] == b["desde"] for a, b in zip(t, t[1:])) and sum(x["horas"] for x in t) == 42
    assert {"desde": "2031-01-06T18:00", "hasta": "2031-01-06T22:00", "nivel": "cara", "precio_medio_eur_kwh": 0.3, "horas": 4} in t
    b = px["mejores_bloques"]
    assert b["1h"] == {"desde": "2031-01-07T03:00", "hasta": "2031-01-07T04:00", "eur_kwh": 0.04}
    assert b["3h"] == {"desde": "2031-01-07T03:00", "hasta": "2031-01-07T06:00", "eur_kwh": 0.04}
    assert b["4h"]["eur_kwh"] == pytest.approx(0.06, abs=1e-4)
    assert px["frase"].startswith("Ahora la luz está a 0,150 €/kWh (media); la hora más barata es mañana a las 03:00 (0,040 €/kWh)")
    assert energia.proximas(_lista(), datetime(2031, 2, 1, tzinfo=timezone.utc))["horas"] == []
    assert px["frase"].endswith("Precios conocidos hasta el 08/01 a las 01:00.")
    assert energia.proximas(_lista()[:47], AHORA)["frase"].endswith("Precios conocidos hasta el final de mañana.")
    assert energia.proximas(_lista()[:23], AHORA)["frase"].endswith("Precios conocidos hasta medianoche.")


def test_bloque_con_hueco_no_es_seguido():
    hs = [{"hora": "2031-01-06T01:00", "eur_kwh": 0.01}, {"hora": "2031-01-06T03:00", "eur_kwh": 0.01}, {"hora": "2031-01-06T04:00", "eur_kwh": 0.2}]
    assert energia.bloque_mas_barato(hs, 2) == {"desde": "2031-01-06T03:00", "hasta": "2031-01-06T05:00", "eur_kwh": 0.105}


def test_calcular_energia_lleva_niveles_y_tramos():
    from tests.test_energia import AHORA as A, _inst, _precios, _rad
    r = energia.calcular(_rad(), _precios(), _inst(kwp=4), A)
    assert r["horas"][0]["nivel"] and r["horas"][0]["periodo"] == "valle" and r["precio"]["nivel_ahora"] == r["horas"][0]["nivel"]
    assert r["precio"]["tramos"] and r["precio"]["tramos"][0]["desde"] == r["horas"][0]["hora"]


def test_buscar_en_el_catalogo():
    assert cl.buscar("la lavadora de 8 kg")["id"] == "lavadora"
    assert cl.buscar("Frigorífico")["id"] == "nevera" and cl.buscar("teles")["id"] == "tv" and cl.buscar("Bombillas")["id"] == "bombilla_led"
    assert cl.buscar("cargador del coche eléctrico")["id"] == "coche" and cl.buscar("IC-7300")["id"] == "emisora_hf"
    assert cl.buscar("termo eléctrico")["id"] == "termo" and cl.buscar("un chisme raro") is None and cl.buscar(None) is None
    for a in cl.APARATOS.values():                                               # todo el catálogo se puede calcular
        assert cl.kwh_dia(cl.resolver({"id": a["id"]}))[0] > 0, a["id"]


def test_resolver_y_kwh():
    r = cl.resolver({"nombre": "Nevera"})
    assert r["modo"] == "potencia" and cl.kwh_dia(r) == (pytest.approx(0.84), "35 W × 24 h/día")
    r = cl.resolver({"nombre": "lavadora", "usos_semana": 7})
    assert r["modo"] == "uso" and cl.kwh_dia(r)[0] == pytest.approx(0.9 + 0.012) and cl.kwh_dia(r)[1] == "0,9 kWh × 7 usos/semana + 0,5 W en espera"
    r = cl.resolver({"nombre": "Tele", "cantidad": 2, "horas_dia": 3})
    assert cl.kwh_dia(r) == (pytest.approx(2 * (0.3 + 0.021)), "2 × 100 W × 3 h/día + 1 W en espera")
    r = cl.resolver({"nombre": "lavadora", "horas_dia": 1})                         # dar horas pasa a potencia
    assert r["modo"] == "potencia" and cl.kwh_dia(r)[0] == pytest.approx(2.0115)
    r = cl.resolver({"nombre": "Acuario", "potencia_w": 50, "horas_dia": 24})
    assert r["id"] is None and r["icono"] == "powerplug" and cl.kwh_dia(r)[0] == pytest.approx(1.2)
    assert cl.kwh_dia(cl.resolver({"nombre": "Otro", "kwh_dia": 3}))[0] == 3
    with pytest.raises(ValueError, match="Falta la potencia"):
        cl.resolver({"nombre": "Acuario"})
    with pytest.raises(ValueError, match="horas al día"):
        cl.resolver({"nombre": "Acuario", "potencia_w": 50, "usos_semana": 3})


def test_calculo_con_pvpc_y_ahorro():
    p = cl.precio_referencia(_lista(), AHORA, None, True)
    assert p["fuente"].startswith("PVPC") and len(p["horas"]) == 24
    r = cl.calcular([{"nombre": "nevera"}, {"nombre": "lavadora", "usos_semana": 7}, {"nombre": "cosa", "potencia_w": 10}], p)
    assert [f["id"] for f in r["aparatos"]] == ["lavadora", "nevera"] and r["avisos"] == ["Falta la potencia (W) y las horas al día de «cosa»"]
    lav = r["aparatos"][0]
    assert lav["mejor"]["desde"] == "2031-01-07T03:00" and lav["mejor"]["duracion_h"] == 2 and lav["mejor"]["ahorro_mes_eur"] > 0
    assert r["aparatos"][1]["mejor"] is None and sum(f["pct"] for f in r["aparatos"]) == 100
    t = r["total"]
    assert t["kwh_dia"] == pytest.approx(0.84 + 0.912, abs=0.01) and t["eur_mes_optimizado"] == pytest.approx(t["eur_mes"] - t["ahorro_mes_eur"], abs=0.01)
    assert r["frase"].startswith("Lo que me has dicho gasta unos 1,8 kWh al día") and "Lo que más gasta: lavadora" in r["frase"]
    assert "Moviendo lavadora a las 03:00" in r["frase"] and r["frase"].endswith("Sin término de potencia ni impuestos.")
    with pytest.raises(ValueError):
        cl.calcular([{"nombre": "cosa"}], p)


def test_precio_fijo_y_orientativo():
    f = cl.precio_referencia(_lista(), AHORA, 0.12, True)
    assert f == {"eur_kwh": 0.12, "fuente": "tu precio fijo", "horas": []}
    r = cl.calcular([{"nombre": "lavadora"}], f)
    assert r["aparatos"][0]["mejor"] is None and r["total"]["ahorro_mes_eur"] == 0
    o = cl.precio_referencia(None, AHORA, None, False)
    assert o["eur_kwh"] == cl.PRECIO_ORIENTATIVO and o["fuente"].startswith("orientativo")


def _mock_precios(monkeypatch):
    async def pre(http):
        ahora = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        from datetime import timedelta
        return [{"utc": (ahora + timedelta(hours=k)).strftime("%Y-%m-%dT%H"), "eur_kwh": 0.05 if k in (5, 6, 7) else 0.18} for k in range(30)]
    monkeypatch.setattr(energia, "precios", pre)


def test_api_precios_y_consumo(cli, monkeypatch):  # noqa: F811
    _mock_precios(monkeypatch)
    p = cli.get("/api/energia/precios").json()
    px = p["proximas"]
    assert px["horas"] and px["ahora"]["nivel"] == "media" and px["mejores_bloques"]["3h"]["eur_kwh"] == 0.05 and "sin impuestos" in p["nota"]
    c = cli.get("/api/energia/aparatos").json()
    assert any(a["id"] == "lavadora" for a in c["aparatos"]) and c["precio_orientativo_eur_kwh"] == 0.15
    r = cli.post("/api/energia/consumo", json={"aparatos": [{"nombre": "nevera"}, {"id": "coche", "usos_semana": 2}], "lat": 41.49, "lon": 2.36})
    assert r.status_code == 200
    j = r.json()
    assert j["aparatos"][0]["id"] == "coche" and j["aparatos"][0]["mejor"]["eur_kwh"] < j["precio"]["eur_kwh"] and j["precio"]["fuente"].startswith("PVPC")
    fuera = cli.post("/api/energia/consumo", json={"aparatos": [{"nombre": "nevera"}], "lat": 48.85, "lon": 2.35}).json()
    assert fuera["precio"]["eur_kwh"] == 0.15
    assert cli.post("/api/energia/consumo", json={"aparatos": [{"nombre": "nevera"}], "precio_fijo": 0.2}).json()["precio"]["fuente"] == "tu precio fijo"
    r = cli.post("/api/energia/consumo", json={"aparatos": [{"nombre": "Acuario"}]}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "Missing the power (W) and hours a day of «Acuario»"
    assert cli.post("/api/energia/consumo", json={"aparatos": []}).status_code == 422
    assert cli.post("/api/energia/consumo", json={"aparatos": [{"nombre": "x", "potencia_w": 99999, "horas_dia": 1}]}).status_code == 422


def test_mis_aparatos(cli, monkeypatch):  # noqa: F811
    _mock_precios(monkeypatch)
    with db.pool().connection() as con:
        con.execute("DELETE FROM energia_aparatos")
    assert cli.get("/api/energia/aparatos/mios").json() == {"aparatos": []}
    r = cli.get("/api/energia/consumo/mio", headers={"Accept-Language": "en"})
    assert r.status_code == 404 and r.json()["detail"] == "You have no saved appliances: use PUT /api/energia/aparatos/mios"
    assert cli.put("/api/energia/aparatos/mios", json={"aparatos": [{"nombre": "Acuario"}]}).status_code == 422
    g = cli.put("/api/energia/aparatos/mios", json={"aparatos": [{"nombre": "nevera"}, {"nombre": "Tele", "cantidad": 2}]}).json()
    assert g["aparatos"] == [{"nombre": "nevera", "cantidad": 1}, {"nombre": "Tele", "cantidad": 2}]
    m = cli.get("/api/energia/consumo/mio").json()
    assert {f["id"] for f in m["aparatos"]} == {"nevera", "tv"} and m["total"]["kwh_dia"] > 0
    assert cli.get("/api/energia/consumo/mio", params={"precio_fijo": 5}).status_code == 422
    assert cli.get("/api/energia/consumo/mio", params={"precio_fijo": 0.2}).json()["precio"]["eur_kwh"] == 0.2
    assert cli.delete("/api/energia/aparatos/mios").status_code == 204 and cli.get("/api/energia/aparatos/mios").json()["aparatos"] == []


async def test_mcp_consumo(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"electricity_prices_next_hours", "appliance_catalog", "electricity_consumption", "my_appliances", "save_my_appliances"} <= nombres
    await mcp_server.appliance_catalog()
    assert api_simulada.vistas[-1].url.path == "/api/energia/aparatos"
    await mcp_server.electricity_consumption(appliances=[{"nombre": "nevera"}], fixed_price=0.13)
    v = api_simulada.vistas[-1]
    assert v.method == "POST" and v.url.path == "/api/energia/consumo" and b'"precio_fijo": 0.13' in v.content.replace(b'":0', b'": 0')
    api_simulada.respuestas["/api/energia/aparatos/mios"] = httpx.Response(200, json={"aparatos": []})
    r = await mcp_server.my_appliances(ctx=_ctx("sub-ana"))
    assert r["aparatos"] == [] and api_simulada.vistas[-1].headers["x-act-as"] == "sub-ana"
    api_simulada.respuestas["/api/energia/aparatos/mios"] = httpx.Response(200, json={"aparatos": [{"nombre": "nevera"}]})
    await mcp_server.my_appliances(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/energia/consumo/mio"
    await mcp_server.save_my_appliances(ctx=_ctx("sub-ana"), appliances=[{"nombre": "tele"}])
    assert api_simulada.vistas[-1].method == "PUT" and api_simulada.vistas[-1].url.path == "/api/energia/aparatos/mios"
    api_simulada.respuestas["/api/energia/precios"] = httpx.Response(200, json={"proximas": {"ahora": {"eur_kwh": 0.1}}, "tarifa": "PVPC"})
    assert (await mcp_server.electricity_prices_next_hours())["ahora"] == {"eur_kwh": 0.1}


def test_aparatos_desde_texto():
    xs = at._aparatos_de("nevera, 2 teles 4 h, lavadora 5 veces por semana y estufa de 2000 W 3 h; coche 12 kWh 2 cargas a la semana")
    assert xs[0] == {"nombre": "nevera"}
    assert xs[1] == {"nombre": "teles", "horas_dia": 4, "cantidad": 2}
    assert xs[2] == {"nombre": "lavadora", "usos_semana": 5}
    assert xs[3] == {"nombre": "estufa", "potencia_w": 2000, "horas_dia": 3}
    assert xs[4] == {"nombre": "coche", "kwh_uso": 12, "usos_semana": 2}
    assert at._aparatos_de("microondas 10 minutos")[0]["horas_dia"] == pytest.approx(0.17)
    d = at._aparatos_de([{"nombre": "Termo", "potencia_w": "1.500 W", "horas_dia": "2,5"}, {"nombre": "Tele", "cantidad": "2"}, 7])
    assert d == [{"nombre": "Termo", "potencia_w": 1500, "horas_dia": 2.5}, {"nombre": "Tele", "cantidad": 2}]
    assert at._aparatos_de(None) == [] and at._aparatos_de("") == []


async def test_asistente_consumo_luz(monkeypatch):
    llamadas, guardado = [], {"aparatos": [{"nombre": "nevera"}, {"nombre": "lavadora", "usos_semana": 4}]}

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("json"), kw.get("params")))
        if path == "/api/energia/aparatos/mios":
            if method == "PUT":
                guardado["aparatos"] = kw["json"]["aparatos"]
            return {"aparatos": guardado["aparatos"]}
        if path == "/api/energia/precios":
            return {"proximas": {"frase": "Ahora la luz…", "ahora": {"eur_kwh": 0.1}, "horas": [{"hora": "x", "eur_kwh": 0.1, "nivel": "media", "periodo": "valle", "utc": "u"}]},
                    "tarifa": "PVPC", "nota": "n"}
        return {"frase": "Lo que me has dicho…", "total": {"eur_mes": 10}, "precio": {"eur_kwh": 0.15}, "aparatos": [{"nombre": "Nevera", "kwh_dia": 1, "extra": 1}],
                "avisos": [], "nota": "n"}
    monkeypatch.setattr(at, "_api", api)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "precio_luz", {})
    assert r["ok"] and r["resultado"]["frase"] == "Ahora la luz…" and r["resultado"]["horas"] == [{"hora": "x", "eur_kwh": 0.1, "nivel": "media", "periodo": "valle"}]
    r = await at.ejecutar(env, "consumo_luz", {"aparatos": "nevera, tele 3 h", "precio_fijo": "0,14"})
    assert r["ok"] and not r["resultado"]["guardados"] and r["resultado"]["aparatos"] == [{"nombre": "Nevera", "cantidad": None, "kwh_dia": 1, "kwh_mes": None,
                                                                                         "eur_mes": None, "pct": None, "suposicion": None, "mejor": None}]
    assert llamadas[-1][1] == "/api/energia/consumo" and llamadas[-1][3]["precio_fijo"] == 0.14 and llamadas[-1][3]["lat"] == 41.49
    assert llamadas[-1][3]["aparatos"] == [{"nombre": "nevera"}, {"nombre": "tele", "horas_dia": 3}]
    r = await at.ejecutar(env, "consumo_luz", {"accion": "añadir", "aparatos": [{"nombre": "Lavadora", "usos_semana": 6}, {"nombre": "secadora"}]})
    assert r["resultado"]["guardados"] and [x["nombre"] for x in guardado["aparatos"]] == ["nevera", "Lavadora", "secadora"]
    await at.ejecutar(env, "consumo_luz", {"accion": "quitar", "aparatos": "la secadora"})
    assert [x["nombre"] for x in guardado["aparatos"]] == ["nevera", "Lavadora"]
    await at.ejecutar(env, "consumo_luz", {})                                     # sin aparatos: su lista guardada
    assert llamadas[-1][1] == "/api/energia/consumo" and len(llamadas[-1][3]["aparatos"]) == 2
    sin = at.Entorno(app=None, http=None, sub=None)
    assert not (await at.ejecutar(sin, "consumo_luz", {}))["ok"]
    r = await at.ejecutar(sin, "consumo_luz", {"accion": "añadir", "aparatos": "nevera"})   # sin cuenta: calcula sin guardar
    assert r["ok"] and not r["resultado"]["guardados"]
    assert "consumo_luz" in at.catalogo_texto() and "precio_luz" in at.catalogo_texto()
