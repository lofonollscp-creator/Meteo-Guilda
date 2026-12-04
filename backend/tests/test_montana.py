"""Paquete V: montaña y nieve. Tiempo en la cumbre, cota de nieve, franjas y aludes (API, alerta, MCP y herramienta del asistente)."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from meteoguilda import alertas, mcp_server, montana
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

AHORA = datetime(2031, 1, 6, 6, 0, tzinfo=timezone.utc)


def _om():
    """Día 6 tranquilo; día 7 nieva de 12 a 20 h (1 cm/h, isoterma 1500 m, rachas 60); día 8 rachas de 80 de 10 a 14 h."""
    h = {k: [] for k in ("time", "temperature_2m", "apparent_temperature", "freezing_level_height", "snowfall", "snow_depth", "precipitation",
                         "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m", "cloud_cover", "weather_code")}
    for k in range(96):
        t = datetime(2031, 1, 6) + timedelta(hours=k)
        nieva = t.day == 7 and 12 <= t.hour <= 20
        racha = 80 if t.day == 8 and 10 <= t.hour < 14 else 60 if nieva else 20
        for key, v in (("time", t.strftime("%Y-%m-%dT%H:00")), ("temperature_2m", -2.0), ("apparent_temperature", -6.0),
                       ("freezing_level_height", 1500.0 if nieva else 2800.0), ("snowfall", 1.0 if nieva else 0.0), ("snow_depth", 0.4),
                       ("precipitation", 1.0 if nieva else 0.0), ("wind_speed_10m", 10.0), ("wind_gusts_10m", float(racha)), ("wind_direction_10m", 0.0),
                       ("cloud_cover", 20.0), ("weather_code", 73 if nieva else 1)):
            h[key].append(v)
    return {"utc_offset_seconds": 0, "elevation": 2400.0, "hourly": h}


def test_parte_de_cumbre():
    r = montana.construir(_om(), None, AHORA)
    assert len(r["horas"]) == 72 and r["altitud_m"] == 2400 and r["altitud_del_modelo"] and r["nieve_suelo_cm"] == 40
    a = r["ahora"]
    assert a["hora"] == "2031-01-06T06:00" and a["isoterma_m"] == 2800 and a["cota_nieve_m"] is None and a["nivel"] == 0 and a["helada"]
    d6, d7, d8 = r["dias"][:3]
    assert d6["nivel"] == 0 and d7["nieve_cm"] == 9.0 and d7["cota_nieve_min_m"] == 1200 and d7["isoterma_min_m"] == 1500 and d7["nivel"] == 1
    assert d8["racha_max_kmh"] == 80 and d8["nivel"] == 2 and r["nieve_72h_cm"] == 9.0
    nevando = next(x for x in r["horas"] if x["hora"] == "2031-01-07T13:00")
    assert nevando["motivos"] == ["rachas de 60 km/h", "nevando"] and nevando["nivel"] == 1
    assert [(w["desde"], w["hasta"]) for w in r["ventanas"]] == [("2031-01-06T08:00", "2031-01-06T18:00"), ("2031-01-07T08:00", "2031-01-07T12:00"),
                                                                ("2031-01-08T14:00", "2031-01-08T18:00")]
    f = montana.frase(r, {"nivel": 3, "nivel_texto": "notable", "zona": "Pirineo catalán"})
    assert f.startswith("Ahora a 2400 m: -2 °C (sensación -6 °C), viento 10 km/h del N con rachas de 20. Isoterma de 0 °C a 2800 m.")
    assert "Nieve nueva en 72 h: ~9 cm, cota mínima ~1200 m." in f and "Mejor franja: 06/01 de 08:00 a 18:00." in f and f.endswith("Peligro de aludes (Pirineo catalán): 3 – notable.")
    assert montana.construir(_om(), 3000, AHORA)["altitud_m"] == 3000


def test_niveles_de_aludes_y_zonas():
    assert montana.nivel_del_texto("PELIGRO DE ALUDES: NOTABLE (3) por encima de 2200 m; limitado (2) por debajo.") == 3
    assert montana.nivel_del_texto("Nivel de peligro 4 en orientaciones norte. Cota de nieve a nivel 2000 m") == 4
    assert montana.nivel_del_texto("El peligro es débil en general.") == 1 and montana.nivel_del_texto("Sin información.") is None
    assert montana.zona_aludes(42.6, 1.0) == "0" and montana.zona_aludes(42.7, -0.4) == "1" and montana.zona_aludes(37.1, -3.4) is None


def test_boletin_de_aemet(monkeypatch):
    montana._aludes.clear()
    monkeypatch.delenv("AEMET_API_KEY", raising=False)
    sin = asyncio.run(montana.aludes(None, 42.6, 1.0))
    assert sin["zona"] == "Pirineo catalán" and sin["nivel"] is None and "clave" in sin["nota"] and sin["enlaces"]
    assert "Sin boletín" in asyncio.run(montana.aludes(None, 37.1, -3.4))["nota"]
    monkeypatch.setenv("AEMET_API_KEY", "k")
    vistas = []

    class Http:
        async def get(self, url, headers=None, timeout=None):
            vistas.append(url)
            if "nivologica" in url:
                return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"estado": 200, "datos": "https://opendata.aemet.es/x"})
            return SimpleNamespace(raise_for_status=lambda: None, content="Peligro de aludes: NOTABLE (3) en el Pirineo.  \nPequeña nieve reciente.".encode("latin-1"))
    r = asyncio.run(montana.aludes(Http(), 42.6, 1.0))
    assert r["nivel"] == 3 and r["nivel_texto"] == "notable" and "Pequeña nieve" in r["texto"] and vistas[0].endswith("/nivologica/0")
    asyncio.run(montana.aludes(Http(), 42.6, 1.0))
    assert len(vistas) == 2                                     # caché de 3 h por zona


def test_api_montana(cli, monkeypatch):  # noqa: F811
    pedidas = []

    async def tiempo(http, lat, lon, altitud):
        pedidas.append(altitud)
        return _om()

    async def aludes(http, lat, lon):
        return {"zona": "Pirineo catalán", "nivel": 2, "nivel_texto": "limitado", "enlaces": []}
    monkeypatch.setattr(montana, "tiempo", tiempo)
    monkeypatch.setattr(montana, "aludes", aludes)
    r = cli.get("/api/montana", params={"lat": 42.65, "lon": 0.98, "altitud": 2950}).json()
    assert pedidas[-1] == 2950 and r["altitud_m"] == 2950 and not r["altitud_del_modelo"] and len(r["horas"]) == 72 and r["aludes"]["nivel"] == 2
    assert r["frase"].endswith("Peligro de aludes (Pirineo catalán): 2 – limitado.") and r["ubicacion"] == {"lat": 42.65, "lon": 0.98}
    assert cli.get("/api/montana/aludes", params={"lat": 42.65, "lon": 0.98}).json()["nivel"] == 2
    assert cli.get("/api/montana", params={"lat": 42.65, "lon": 0.98, "altitud": 12000}).status_code == 422


def test_alerta_montana():
    manana = datetime(2031, 1, 7, 0, 0, tzinfo=timezone.utc)

    async def m(lat, lon, alt):
        return {**montana.construir(_om(), alt, manana), "aludes": {"zona": "Pirineo catalán", "nivel": 3, "nivel_texto": "notable"}}
    f = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None, montana=m)

    def ev(**p):
        a = {"id": 4, "tipo": "montana", "params": alertas.validar("montana", {"lat": 42.65, "lon": 0.98, "nombre": "Tuc", **p})}
        return asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, manana))
    d = ev(variable="nieve", umbral=5)
    assert d[0]["titulo"] == "Nieve en la montaña · Tuc" and d[0]["cuerpo"] == "~9 cm de nieve nueva en las próximas 24 h (2400 m) (tu umbral: 5 cm)." and d[0]["clave"] == "montana:4:2031-01-07"
    assert ev(variable="nieve", umbral=20) == []
    assert ev(variable="cota", umbral=1500)[0]["cuerpo"] == "Cota de nieve hasta ~1200 m hacia las 12:00 (tu umbral: 1500 m)." and ev(variable="cota", umbral=1000) == []
    assert ev(variable="viento", umbral=55)[0]["valor"] == 60 and ev(variable="viento", umbral=70) == []
    assert ev(variable="aludes", umbral=3)[0]["titulo"] == "Peligro de aludes 3 – notable · Tuc" and ev(variable="aludes", umbral=4) == []
    assert "montana" in alertas.catalogo()["parametros"]


async def test_mcp_montana(api_simulada):  # noqa: F811
    await mcp_server.mountain_report(lat=42.65, lon=0.98, altitude=2950)
    q = api_simulada.vistas[-1].url
    assert q.path == "/api/montana" and q.params["altitud"] == "2950"
    await mcp_server.mountain_report(lat=42.65, lon=0.98)
    assert "altitud" not in api_simulada.vistas[-1].url.params
    await mcp_server.avalanche_bulletin(lat=42.65, lon=0.98)
    assert api_simulada.vistas[-1].url.path == "/api/montana/aludes"
    await mcp_server.create_alert(ctx=_ctx("sub-ana"), tipo="montana", params={"lat": 42.65, "lon": 0.98, "variable": "cota", "umbral": 1200})
    assert api_simulada.vistas[-1].url.path == "/api/alertas" and b'"montana"' in api_simulada.vistas[-1].content


async def test_asistente_montana(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((path, kw.get("params")))
        return {**montana.construir(_om(), kw["params"].get("altitud"), AHORA), "aludes": {"zona": "Pirineo catalán", "nivel": 2, "nivel_texto": "limitado", "texto": "x" * 3000},
                "frase": "Ahora…", "nota": "n"}

    async def res(env, q):
        return {"name": "Tuc de Mulleres", "lat": 42.63, "lon": 0.71}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa=None)
    r = await at.ejecutar(env, "montana", {"lugar": "Tuc de Mulleres", "altitud": "3010 m"})
    assert r["ok"] and llamadas[-1] == ("/api/montana", {"lat": 42.63, "lon": 0.71, "altitud": 3010.0}) and r["resultado"]["altitud_m"] == 3010
    assert r["resultado"]["aludes"]["nivel"] == 2 and len(r["resultado"]["aludes"]["texto"]) == 1200 and "horas" not in r["resultado"]
    assert not (await at.ejecutar(env, "montana", {"lugar": "Tuc", "altitud": "alto"}))["ok"]
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "montana", "lugar": "Tuc de Mulleres", "variable": "cota", "umbral": "1.500"})
    al = r["tarjeta"]["alerta"]
    assert r["ok"] and al["params"]["variable"] == "cota" and al["params"]["umbral"] == 1500 and al["nombre"] == "Cota de nieve ≤ 1500 m en Tuc de Mulleres"
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "montana", "lugar": "Tuc de Mulleres", "variable": "aludes"})
    assert r["tarjeta"]["alerta"]["params"]["umbral"] == 3 and r["tarjeta"]["alerta"]["nombre"] == "Aludes ≥ 3 en Tuc de Mulleres"
    assert not (await at.ejecutar(env, "crear_alerta", {"tipo": "montana", "lugar": "Tuc", "variable": "lluvia"}))["ok"]
    assert "montana" in at.catalogo_texto()
