"""Paquete F: parte de mar y playa por actividad (terral, bandera, mareas y franjas): API, alerta, MCP y herramienta del asistente."""
import asyncio
import math
from datetime import datetime, timezone
from types import SimpleNamespace

from meteoguilda import alertas, mar, mar_parte, mcp_server
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

NOW = datetime(2026, 11, 23, 10, 5, tzinfo=timezone.utc)


def _marine(ola=0.3, marea=1.0):
    t = [f"2026-11-23T{h:02d}:00" for h in range(24)] + [f"2026-11-24T{h:02d}:00" for h in range(24)]
    n = len(t)
    d = {"utc_offset_seconds": 0, "hourly": {"time": t, "wave_height": [ola] * n, "wave_period": [6.0] * n, "wave_direction": [135] * n,
                                              "swell_wave_height": [0.2] * n, "swell_wave_period": [8.0] * n, "sea_surface_temperature": [20.0] * n,
                                              "sea_level_height_msl": [round(marea * math.sin(2 * math.pi * i / 12.4), 3) for i in range(n)]}}
    return mar.summarize(d, 41.49, 2.36, NOW)


def _summary(dir_deg=315.0, viento_ms=3.0, racha_ms=6.0):
    steps = []
    for k in range(16):
        dia, h = 23 + (9 + 3 * k) // 24, (9 + 3 * k) % 24
        steps.append({"time": f"2026-11-{dia}T{h:02d}:00", "wind_speed_10m": {"mean": viento_ms}, "wind_gusts_10m": {"max": racha_ms},
                      "wind_direction_10m": {"mean": dir_deg}, "cape": {"max": 0}, "precipitation": {"mean": 0}})
    return {"steps": steps, "utc_offset_s": 0}


def test_geometria_y_terral():
    assert mar_parte.media_rumbos([90, 120, 150, 180]) == 135
    assert mar_parte.media_rumbos(list(range(0, 360, 30))) is None              # mar por todas partes
    assert mar_parte.es_terral(315, 135) and not mar_parte.es_terral(135, 135) and not mar_parte.es_terral(None, 135)
    la, lo = mar_parte._destino(41.0, 2.0, 90, 4.0)
    assert la == 41.0 and 2.04 < lo < 2.05


def test_bano_sin_y_con_terral_paddle_y_surf():
    r = mar_parte.construir(_marine(), _summary(), "baño", None)
    assert r["hay_mar"] and r["bandera_ahora"] == "verde" and r["ahora"]["nivel"] == 0 and r["agua_c"] == 20.0
    assert r["ventanas"][0] == {"desde": "2026-11-23T10:00", "hasta": "2026-11-23T21:00", "horas": 11, "ola_m": [0.3, 0.3], "racha_max_kmh": 22, "bandera": "verde"}
    assert r["ventanas"][1]["desde"] == "2026-11-24T07:00" and r["frase"].startswith("Baño ahora: bien.")
    r = mar_parte.construir(_marine(), _summary(), "baño", 135)
    assert r["ahora"]["terral"] and r["ahora"]["nivel"] == 1 and "terral de 11 km/h (te aleja de la orilla)" in r["ahora"]["motivos"]
    assert r["orientacion"]["texto"] == "el mar queda al SE" and r["ventanas"] == []
    p = mar_parte.construir(_marine(), _summary(), "paddle", 135)
    assert p["ahora"]["nivel"] == 2 and "desaconsejado" in p["frase"]
    s = mar_parte.construir(_marine(), _summary(), "surf", None)
    assert s["ahora"]["nivel"] == 2 and s["ahora"]["motivos"][0] == "poca ola (0.3 m)" and "Ninguna franja" in s["frase"]
    grande = mar_parte.construir(_marine(ola=1.8), _summary(racha_ms=16), "baño", None)
    assert grande["bandera_ahora"] == "roja" and grande["ahora"]["nivel"] == 2
    sin_viento = mar_parte.construir(_marine(), None, "kayak", None)
    assert sin_viento["ahora"]["viento_kmh"] is None and sin_viento["ahora"]["nivel"] == 0
    assert mar_parte.construir(mar.summarize({"hourly": {"time": ["2026-11-23T10:00"], "wave_height": [None]}}, 40, -3, NOW), None, "baño", None)["hay_mar"] is False


def test_mareas():
    m = mar_parte.mareas(_marine()["horas"])
    assert m["carrera_m"] > 1.5 and {e["tipo"] for e in m["eventos"]} == {"pleamar", "bajamar"} and "anuario" in m["nota"]
    assert "inapreciables" in mar_parte.mareas(_marine(marea=0.05)["horas"])["nota"]
    assert mar_parte.mareas([{"hora": "x", "nivel_m": None}]) is None


def test_orientacion_estimada():
    mar_parte._orientaciones.clear()
    con_mar = {90, 120, 150, 180}

    class Http:
        async def get(self, url, params):
            lats = params["latitude"].split(",")
            datos = [{"hourly": {"wave_height": [0.4] if r in con_mar else [None]}} for r, _ in zip(range(0, 360, 30), lats)]
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: datos)
    assert asyncio.run(mar_parte.orientacion(Http(), 41.49, 2.36)) == 135
    assert (41.49, 2.36) in mar_parte._orientaciones


def test_api_parte(cli, monkeypatch):  # noqa: F811
    async def fetch(http, lat, lon):
        return _marine()

    async def orient(http, lat, lon):
        return 135
    monkeypatch.setattr(mar_parte.mar_mod, "fetch", fetch)
    monkeypatch.setattr(mar_parte, "orientacion", orient)
    r = cli.get("/api/mar/parte", params={"lat": 41.49, "lon": 2.36, "actividad": "kayak"}).json()
    assert r["hay_mar"] and r["actividad"] == "kayak" and r["orientacion"]["mar_hacia"] == 135 and len(r["horas"]) == 38 and r["mareas"]
    assert cli.get("/api/mar/parte", params={"lat": 41.49, "lon": 2.36, "actividad": "bano"}).json()["actividad"] == "baño"
    r = cli.get("/api/mar/parte", params={"lat": 41.49, "lon": 2.36, "actividad": "moto"}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"].startswith("Invalid sea activity. Options: baño")
    assert len(cli.get("/api/mar/actividades").json()["actividades"]) == 6


def test_alerta_de_buen_mar():
    async def m(lat, lon):
        return _marine()

    async def s(lat, lon):
        return _summary()
    f = alertas.Fuentes(resumen=s, mar=m, tropo=None, solar=None, pasos=None, avisos=None)
    a = {"id": 7, "tipo": "mar", "params": alertas.validar("mar", {"lat": 41.49, "lon": 2.36, "nombre": "la playa", "actividad": "kayak"})}
    d = asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, NOW))
    assert len(d) == 1 and d[0]["titulo"] == "Buen mar para kayak · la playa" and d[0]["clave"] == "mar:7:2026-11-23T10"
    assert "bandera orientativa verde" in d[0]["cuerpo"]
    a["params"]["orientacion_mar"] = 135
    a["params"]["actividad"] = "paddle"
    assert asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, NOW)) == []


async def test_mcp_parte_de_mar(api_simulada):  # noqa: F811
    await mcp_server.sea_report(lat=41.49, lon=2.36, activity="kayak", sea_bearing=135)
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/mar/parte" and req.url.params["actividad"] == "kayak" and req.url.params["orientacion_mar"] == "135"
    await mcp_server.sea_activities()
    assert api_simulada.vistas[-1].url.path == "/api/mar/actividades"
    await mcp_server.create_alert(ctx=_ctx("sub-ana"), tipo="mar", params={"lat": 41.49, "lon": 2.36, "actividad": "surf"})
    assert api_simulada.vistas[-1].url.path == "/api/alertas" and b'"mar"' in api_simulada.vistas[-1].content


async def test_asistente_parte_mar_y_alerta(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((path, kw.get("params")))
        return {"ubicacion": {}, **mar_parte.construir(_marine(), _summary(), kw["params"]["actividad"], 135)}

    async def res(env, q):
        return {"name": "Premià de Mar", "lat": 41.49, "lon": 2.36}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "parte_mar", {"lugar": "Premià de Mar", "actividad": "kayak"})
    assert r["ok"] and llamadas[-1][0] == "/api/mar/parte" and r["resultado"]["ahora"]["terral"] and r["resultado"]["orientacion"] == "el mar queda al SE"
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "mar", "lugar": "Premià de Mar", "actividad": "Paddle"})
    assert r["ok"] and r["tarjeta"]["alerta"]["params"]["actividad"] == "paddle" and r["tarjeta"]["alerta"]["nombre"] == "Buen mar para paddle surf en Premià de Mar"
    assert not (await at.ejecutar(env, "crear_alerta", {"tipo": "mar", "actividad": "moto"}))["ok"]
    assert "parte_mar" in at.catalogo_texto()
