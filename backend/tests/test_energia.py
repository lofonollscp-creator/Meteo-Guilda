"""Paquete I: energía en casa. Producción solar prevista, precio PVPC y mejores horas para gastar (API, alerta, MCP y herramienta del asistente)."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from meteoguilda import alertas, db, energia, mcp_server
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

DIA = date(2031, 1, 6)
AHORA = datetime(2031, 1, 6, 6, 0, tzinfo=timezone.utc)          # 07:00 en UTC+1


def _rad(dia=DIA):
    t, g, tt = [], [], []
    for k in range(48):
        d = datetime(dia.year, dia.month, dia.day) + timedelta(hours=k)
        t.append(d.strftime("%Y-%m-%dT%H:00"))
        g.append(600.0 if 9 <= d.hour < 17 else 0.0)
        tt.append(10.0)
    return {"utc_offset_seconds": 3600, "hourly": {"time": t, "global_tilted_irradiance": g, "temperature_2m": tt}}


def _precios(dia=DIA):
    out = []
    for k in range(47):
        u = datetime(dia.year, dia.month, dia.day, tzinfo=timezone.utc) + timedelta(hours=k)
        barata = u.day != dia.day and u.hour in (2, 3)
        out.append({"utc": u.strftime("%Y-%m-%dT%H"), "eur_kwh": 0.05 if barata else 0.20})
    return out


def test_leer_ree_y_espana():
    d = {"included": [{"type": "PVPC", "attributes": {"title": "PVPC", "values": [
            {"value": 120.0, "datetime": "2031-01-06T00:00:00.000+01:00"}, {"value": 100.0, "datetime": "2031-01-06T01:00:00.000+01:00"},
            {"value": 200.0, "datetime": "2031-01-06T01:15:00.000+01:00"}]}},
        {"type": "Precio mercado spot", "attributes": {"title": "Precio mercado spot", "values": [{"value": 999, "datetime": "2031-01-06T00:00:00.000+01:00"}]}}]}
    assert energia.leer_ree(d) == [{"utc": "2031-01-05T23", "eur_kwh": 0.12}, {"utc": "2031-01-06T00", "eur_kwh": 0.15}]
    assert energia.en_espana(41.49, 2.36) and energia.en_espana(28.1, -15.4) and energia.en_espana(39.57, 2.65) and not energia.en_espana(48.85, 2.35)


def test_produccion_por_hora():
    assert energia.kwh_hora(4, 1000, 25) == pytest.approx(4 * 0.86 * (1 - 0.004 * 31.25), abs=0.01)
    assert energia.kwh_hora(0, 800, 20) == 0 and energia.kwh_hora(4, None, 20) == 0 and energia.kwh_hora(4, -5, 20) == 0
    assert energia.kwh_hora(4, 600, 10) == pytest.approx(2.03, abs=0.02)


def _inst(**kw):
    return energia.Instalacion(**kw).model_dump()


def test_con_placas_y_precio():
    r = energia.calcular(_rad(), _precios(), _inst(kwp=4), AHORA)
    assert r["horas"][0]["hora"] == "2031-01-06T07:00" and r["horas"][0]["eur_kwh"] == 0.20
    v = r["ventanas"]
    assert [w["desde"] for w in v] == ["2031-01-06T09:00", "2031-01-06T11:00", "2031-01-06T13:00"]
    assert v[0]["hasta"] == "2031-01-06T11:00" and v[0]["coste_eur"] == 0 and v[0]["solar_pct"] == 100 and v[0]["ahorro_vs_peor_eur"] == 0.4
    assert r["produccion_por_dia_kwh"]["2031-01-06"] == pytest.approx(16.3, abs=0.2) and r["precio"]["min"] == {"hora": "2031-01-07T03:00", "eur_kwh": 0.05}
    assert r["frase"].startswith("Mejor momento para 2 kWh en 2 h: hoy de 09:00 a 11:00 (tus placas cubren ~100 %, te costaría ~0,00 €")
    assert "Producción prevista hoy: 16," in r["frase"] and r["frase"].endswith("Luz ahora: 0,200 €/kWh.") and r["tarifa"].startswith("PVPC")


def test_solo_precio_y_solo_sol():
    r = energia.calcular(None, _precios(), _inst(), AHORA)
    w = r["ventanas"][0]
    assert w["desde"] == "2031-01-07T03:00" and w["hasta"] == "2031-01-07T05:00" and w["coste_eur"] == 0.1 and w["solar_pct"] == 0
    assert r["frase"] == "Mejor momento para 2 kWh en 2 h: mañana de 03:00 a 05:00 (te costaría ~0,10 €, 0,30 € menos que en la peor hora). Luz ahora: 0,200 €/kWh."
    s = energia.calcular(_rad(), None, _inst(kwp=4, consumo_kwh=6, duracion_h=3), AHORA)
    assert s["precio"] is None and s["ventanas"][0]["desde"] == "2031-01-06T09:00" and s["ventanas"][0]["coste_eur"] is None and s["ventanas"][0]["solar_pct"] == 100
    assert energia.calcular(None, None, _inst(), AHORA)["frase"].startswith("Sin datos")


def test_alerta_energia():
    async def fuente(lat, lon, kwp, inc, ori):
        return {"rad": _rad() if kwp else None, "precios": _precios()}
    f = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None, energia=fuente)
    a = {"id": 5, "tipo": "energia", "params": alertas.validar("energia", {"lat": 41.49, "lon": 2.36, "nombre": "casa"})}
    noche = datetime(2031, 1, 6, 20, 30, tzinfo=timezone.utc)                  # 21:30 en Madrid
    d = asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, noche))
    assert len(d) == 1 and d[0]["titulo"] == "Mañana, mejor de 03:00 a 05:00 · casa" and d[0]["clave"] == "energia:5:2031-01-06"
    assert d[0]["cuerpo"] == "Para 2 kWh en 2 h: luz a 0,050 €/kWh, ~0,10 €."
    assert asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, datetime(2031, 1, 6, 15, 0, tzinfo=timezone.utc))) == []
    a["params"]["kwp"] = 4
    d = asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, noche))
    assert d[0]["titulo"].startswith("Mañana, mejor de 09:00 a 11:00") and "placas ~100 %" in d[0]["cuerpo"]
    sin = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None)
    assert asyncio.run(alertas.evaluar(a, alertas._Memo(sin), alertas.DEF_PREFS, noche)) == []


def _mock_fuentes(monkeypatch):
    hoy = datetime.now(timezone.utc).date()

    async def rad(http, lat, lon, inc, ori):
        return _rad(hoy)

    async def pre(http):
        return _precios(hoy)
    monkeypatch.setattr(energia, "radiacion", rad)
    monkeypatch.setattr(energia, "precios", pre)


def test_api_energia_y_precios(cli, monkeypatch):  # noqa: F811
    _mock_fuentes(monkeypatch)
    r = cli.get("/api/energia", params={"lat": 41.49, "lon": 2.36, "kwp": 4, "consumo_kwh": 1.5, "duracion_h": 1})
    assert r.status_code == 200 and r.json()["ventanas"] and r.json()["precio"] and r.json()["instalacion"]["kwp"] == 4
    r = cli.get("/api/energia", params={"lat": 48.85, "lon": 2.35}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "No panels (kwp) and outside Spain: nothing to calculate"
    fuera = cli.get("/api/energia", params={"lat": 48.85, "lon": 2.35, "kwp": 3}).json()
    assert fuera["precio"] is None and "solo está para España" in fuera["nota"]
    p = cli.get("/api/energia/precios").json()
    assert len(p["precios"]) == 47 and p["precios"][0]["hora"].endswith(":00") and p["unidad"] == "€/kWh"


def test_instalacion_guardada(cli, monkeypatch):  # noqa: F811
    _mock_fuentes(monkeypatch)
    with db.pool().connection() as con:
        con.execute("DELETE FROM energia_instalaciones")
    assert cli.get("/api/energia/instalacion").json() == {"instalacion": None}
    r = cli.get("/api/energia/mia", headers={"Accept-Language": "en"})
    assert r.status_code == 404 and r.json()["detail"] == "You have no saved panels: use PUT /api/energia/instalacion"
    g = cli.put("/api/energia/instalacion", json={"kwp": 3.2, "orientacion": 200, "lat": 41.49123, "lon": 2.36789, "nombre": "Casa"}).json()["instalacion"]
    assert g["lat"] == 41.49 and g["lon"] == 2.37 and g["kwp"] == 3.2
    m = cli.get("/api/energia/mia", params={"consumo_kwh": 10, "duracion_h": 4}).json()
    assert m["instalacion"]["consumo_kwh"] == 10 and m["instalacion"]["duracion_h"] == 4 and m["ubicacion"] == {"lat": 41.49, "lon": 2.37}
    assert cli.put("/api/energia/instalacion", json={"kwp": 500}).status_code == 422
    assert cli.delete("/api/energia/instalacion").status_code == 204 and cli.get("/api/energia/instalacion").json()["instalacion"] is None


async def test_mcp_energia(api_simulada):  # noqa: F811
    await mcp_server.energy_best_hours(lat=41.49, lon=2.36, kwp=4, load_kwh=15, hours=4)
    q = api_simulada.vistas[-1].url
    assert q.path == "/api/energia" and q.params["kwp"] == "4" and q.params["consumo_kwh"] == "15" and q.params["orientacion"] == "180"
    await mcp_server.electricity_prices()
    assert api_simulada.vistas[-1].url.path == "/api/energia/precios"
    await mcp_server.my_solar_setup(ctx=_ctx("sub-ana"), load_kwh=1.5)
    assert api_simulada.vistas[-1].url.path == "/api/energia/mia" and api_simulada.vistas[-1].url.params["consumo_kwh"] == "1.5"
    await mcp_server.save_solar_setup(ctx=_ctx("sub-ana"), kwp=3.5, lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].method == "PUT" and api_simulada.vistas[-1].url.path == "/api/energia/instalacion"
    await mcp_server.create_alert(ctx=_ctx("sub-ana"), tipo="energia", params={"lat": 41.49, "lon": 2.36, "kwp": 4})
    assert api_simulada.vistas[-1].url.path == "/api/alertas" and b'"energia"' in api_simulada.vistas[-1].content


async def test_asistente_energia(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("params"), kw.get("json")))
        if path == "/api/energia/mia":
            raise at.ErrorHerramienta("404: No tienes placas guardadas")
        if path == "/api/energia/instalacion":
            return {"instalacion": kw["json"]}
        return {"frase": "Mejor momento…", "ventanas": [], "produccion_por_dia_kwh": {}, "precio": None, "instalacion": {}, "nota": "", "horas": [1, 2]}

    async def res(env, q):
        return {"name": "Premià de Mar", "lat": 41.49, "lon": 2.36}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "energia", {"lugar": "casa", "consumo_kwh": "1,5"})
    assert r["ok"] and r["resultado"]["frase"] == "Mejor momento…" and "horas" not in r["resultado"]
    assert [x[1] for x in llamadas[-2:]] == ["/api/energia/mia", "/api/energia"] and llamadas[-1][3]["consumo_kwh"] == 1.5
    r = await at.ejecutar(env, "energia", {"lugar": "casa", "kwp": 4, "duracion_h": 3})
    assert llamadas[-1][1] == "/api/energia" and llamadas[-1][3]["kwp"] == 4 and llamadas[-1][3]["duracion_h"] == 3
    r = await at.ejecutar(env, "energia", {"lugar": "casa", "kwp": 3.2, "accion": "guardar"})
    assert r["ok"] and llamadas[-1][:3] == ("PUT", "/api/energia/instalacion", True) and r["resultado"]["guardada"]["kwp"] == 3.2
    assert not (await at.ejecutar(env, "energia", {"lugar": "casa", "accion": "guardar"}))["ok"]
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "energia", "kwp": "4", "consumo_kwh": 15, "duracion_h": 4})
    al = r["tarjeta"]["alerta"]
    assert r["ok"] and al["tipo"] == "energia" and al["params"]["kwp"] == 4.0 and al["params"]["duracion_h"] == 4 and al["nombre"] == "Mejores horas de luz en Premià de Mar"
    assert "energia" in at.catalogo_texto()
