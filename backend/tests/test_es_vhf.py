"""Paquete H: VHF ahora. Esporádica E con spots de PSKReporter y tropo por direcciones (API, alerta, MCP y herramienta del asistente)."""
import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

from meteoguilda import alertas, es_vhf, mcp_server, radio
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

QTH = (41.49, 2.36)                               # Premià de Mar (JN11)
ROMA, LONDRES, BCN_CERCA, NUEVA_YORK = (41.9, 12.5), (51.5, -0.5), (42.0, 3.0), (40.7, -74.0)


def _rep(tx, rx, mhz=50.313, hace_s=120, modo="FT8"):
    return (f'<receptionReport receiverCallsign="RX1" receiverLocator="{radio.to_locator(*rx)}" senderCallsign="TX1" '
            f'senderLocator="{radio.to_locator(*tx)}" frequency="{int(mhz * 1e6)}" flowStartSeconds="{int(time.time()) - hace_s}" mode="{modo}" sNR="-12" />')


def _xml(*reps):
    return "<receptionReports>" + "".join(reps) + '<receptionReport receiverCallsign="X" receiverLocator="" senderLocator="JN11" frequency="50313000" /></receptionReports>'


def _lista(*reps):
    return es_vhf.leer_xml(_xml(*reps))


def test_leer_xml_y_geometria():
    lista = _lista(_rep(ROMA, LONDRES), _rep(QTH, BCN_CERCA))
    assert len(lista) == 2 and 1300 < lista[0]["km"] < 1600 and lista[0]["mhz"] == 50.313 and lista[0]["modo"] == "FT8" and lista[0]["snr"] == -12
    assert es_vhf.es_del_spot(lista[0], "6m") == "sencillo" and es_vhf.es_del_spot(lista[1], "6m") is None
    assert es_vhf.es_del_spot({"km": 3500}, "6m") == "doble" and es_vhf.es_del_spot({"km": 3500}, "2m") is None
    assert 1.0 <= es_vhf.sec_incidencia(1) < 1.01 and es_vhf.sec_incidencia(500) < es_vhf.sec_incidencia(2000) < 10
    la, lo = es_vhf.punto_medio(ROMA, LONDRES)
    assert 45 < la < 48.5 and 4 < lo < 8.5


def test_es_abierta_para_ti_y_cerrada_lejos():
    lista = _lista(_rep(ROMA, LONDRES), _rep(ROMA, LONDRES, 50.323), _rep(QTH, BCN_CERCA), _rep(NUEVA_YORK, LONDRES))
    r = es_vhf.analizar(lista, "6m", *QTH)
    assert r["estado"] == "abierta" and r["spots_es"] == 2 and r["total_spots"] == 4
    n = r["nubes"][0]
    assert n["alcanzable"] and n["spots"] == 2 and 350 <= n["dist_km"] <= 1150 and n["alcance"]["km"] == 2 * n["dist_km"]
    assert r["frase"].startswith(f"Esporádica E abierta en 6m: nube hacia el {n['rumbo_texto']}") and r["muf_estimada_mhz"] >= 50 and not r["posible_2m"]
    assert r["caminos"][0]["tipo"] == "sencillo" and r["caminos"][0]["hace_min"] == 2
    lejos = es_vhf.analizar(lista, "6m", 28.1, -15.4)          # Canarias: la nube queda a más de 2500 km
    assert lejos["estado"] == "cerrada" and "Sin esporádica E en 6m" in lejos["frase"]
    viejo = es_vhf.analizar(_lista(_rep(ROMA, LONDRES, hace_s=3600)), "6m", *QTH)
    assert viejo["estado"] == "cerrada"


def test_2m_posible_y_nube_fuera_del_salto():
    seis = _lista(_rep(ROMA, LONDRES))
    dos = _lista(_rep(ROMA, LONDRES, 144.174))
    r = es_vhf.analizar(seis, "6m", *QTH, otras={"2m": dos})
    assert r["posible_2m"] and r["spots_2m_es"] == 1 and "2 m" in r["frase"]
    r2 = es_vhf.analizar(dos, "2m", *QTH)
    assert r2["estado"] == "abierta" and r2["posible_2m"] and r2["foes_mhz"] > 14
    # desde Roma la nube (sobre Suiza/Francia) queda a ~800 km: sí; desde Lisboa, en la zona pero no en el salto
    z = es_vhf.analizar(seis, "6m", 38.7, -9.1)
    assert z["estado"] in ("en_la_zona", "cerrada")
    if z["estado"] == "en_la_zona":
        assert "no en el salto" in z["frase"]


def test_spots_compartidos_y_espera_tras_fallo(monkeypatch):
    for b in es_vhf._spots:
        es_vhf._spots[b] = {"t": 0.0, "intento": 0.0, "lista": [], "error": None}
    llamadas = []

    class Http:
        fallar = False

        async def get(self, url, params, timeout, headers):
            llamadas.append(params)
            if self.fallar:
                raise es_vhf.httpx.ConnectError("caído")
            return SimpleNamespace(raise_for_status=lambda: None, content=_xml(_rep(ROMA, LONDRES)).encode())
    h = Http()
    c = asyncio.run(es_vhf.spots(h, "6m"))
    assert len(c["lista"]) == 1 and llamadas[0]["frequency"] == "50000000-54000000" and llamadas[0]["flowStartSeconds"] == -900
    asyncio.run(es_vhf.spots(h, "6m"))
    assert len(llamadas) == 1                                     # caché de 5 min compartida
    h.fallar = True
    c = asyncio.run(es_vhf.spots(h, "2m"))
    assert c["error"] and c["lista"] == [] and len(llamadas) == 2
    asyncio.run(es_vhf.spots(h, "2m"))
    assert len(llamadas) == 2                                     # tras un fallo, espera


def _serie(grad):
    return {"serie": [{"time": f"2026-12-04T{h:02d}:00", "gradient": grad if h == 18 else -40, "cat": radio.classify_gradient(grad if h == 18 else -40),
                       "level_hpa": 850} for h in range(24)]}


def test_tropo_por_direcciones(monkeypatch):
    monkeypatch.setattr(radio, "propagation_series", lambda d, now=None: d)
    puntos = [(None, *QTH)] + [(rb, *radio.destination(*QTH, rb, 150)) for rb in range(0, 360, 45)]
    datos = [_serie(-40)] + [_serie(-170 if rb == 135 else -90 if rb == 180 else -40) for rb in range(0, 360, 45)]
    r = es_vhf.tropo_direcciones(datos, *QTH, puntos)
    assert len(r["direcciones"]) == 8 and r["mejor"]["rumbo_texto"] == "SE" and r["mejor"]["cat"] == "conducto" and r["mejor"]["time"].endswith("18:00")
    assert r["frase"].startswith("Tropo: conducto hacia el SE hacia las 18:00") and "Mejora hacia: SE, S." in r["frase"] and r["locator"] == radio.to_locator(*QTH)
    plano = es_vhf.tropo_direcciones([_serie(-40)] * 9, *QTH, puntos)
    assert plano["frase"].startswith("Tropo normal en todas direcciones")


def test_api_es_tropo_y_vhf(cli, monkeypatch):  # noqa: F811
    lista = _lista(_rep(ROMA, LONDRES))

    async def spots(http, banda):
        return {"t": time.time(), "intento": time.time(), "lista": lista if banda == "6m" else [], "error": None}

    async def tropo(http, lat, lon):
        return {"frase": "Tropo normal en todas direcciones en las próximas 24 h.", "direcciones": [], "mejor": None}
    monkeypatch.setattr(es_vhf, "spots", spots)
    monkeypatch.setattr(es_vhf, "tropo", tropo)
    r = cli.get("/api/radio/es", params={"lat": QTH[0], "lon": QTH[1], "banda": "6 m"}).json()
    assert r["estado"] == "abierta" and r["locator"] == radio.to_locator(*QTH) and r["actualizado"] and "PSKReporter" in r["fuente"]
    r = cli.get("/api/radio/es", params={"lat": QTH[0], "lon": QTH[1], "banda": "10m"}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "Invalid band for sporadic E. Options: 6m, 4m, 2m"
    assert cli.get("/api/radio/tropo", params={"lat": QTH[0], "lon": QTH[1]}).json()["mejor"] is None
    v = cli.get("/api/radio/vhf", params={"lat": QTH[0], "lon": QTH[1]}).json()
    assert v["es"]["estado"] == "abierta" and v["frase"].startswith("Esporádica E abierta en 6m") and "Tropo normal" in v["frase"]


def test_alerta_es():
    lista = _lista(_rep(ROMA, LONDRES))

    async def es(banda):
        return {"lista": lista if banda == "6m" else []}
    f = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None, es=es)
    a = {"id": 9, "tipo": "es", "params": alertas.validar("es", {"lat": QTH[0], "lon": QTH[1], "nombre": "casa"})}
    assert a["params"]["banda"] == "6m"
    d = asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, datetime.now(timezone.utc)))
    assert len(d) == 1 and d[0]["titulo"].startswith("Se abre 6m por esporádica E hacia el ") and d[0]["titulo"].endswith(" · casa")
    assert d[0]["clave"].startswith("es:9:") and d[0]["url"] == "/#/radio"
    a["params"]["banda"] = "2m"
    assert asyncio.run(alertas.evaluar(a, alertas._Memo(f), alertas.DEF_PREFS, datetime.now(timezone.utc))) == []
    sin = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None)
    assert asyncio.run(alertas.evaluar(a, alertas._Memo(sin), alertas.DEF_PREFS, datetime.now(timezone.utc))) == []
    assert "es" in alertas.catalogo()["parametros"] and "es" in alertas.TIPOS


async def test_mcp_vhf(api_simulada):  # noqa: F811
    await mcp_server.sporadic_e(lat=41.49, lon=2.36, band="2m")
    assert api_simulada.vistas[-1].url.path == "/api/radio/es" and api_simulada.vistas[-1].url.params["banda"] == "2m"
    await mcp_server.tropo_directions(lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].url.path == "/api/radio/tropo"
    await mcp_server.vhf_now(lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].url.path == "/api/radio/vhf"
    await mcp_server.create_alert(ctx=_ctx("sub-ana"), tipo="es", params={"lat": 41.49, "lon": 2.36, "banda": "6m"})
    assert api_simulada.vistas[-1].url.path == "/api/alertas" and b'"es"' in api_simulada.vistas[-1].content


async def test_asistente_vhf_y_alerta(monkeypatch):
    llamadas = []
    lista = _lista(_rep(ROMA, LONDRES))

    async def api(env, method, path, **kw):
        llamadas.append((path, kw.get("params")))
        if path == "/api/radio/es":
            return es_vhf.analizar(lista, kw["params"]["banda"], kw["params"]["lat"], kw["params"]["lon"])
        return {"frase": "Tropo normal.", "mejor": None, "direcciones": [{"rumbo_texto": "N", "peor_24h": {"cat": "normal"}}]}

    async def res(env, q):
        return {"name": "Premià de Mar", "lat": 41.49, "lon": 2.36}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "vhf", {"lugar": "Premià de Mar"})
    assert r["ok"] and r["resultado"]["esporadica_e"]["estado"] == "abierta" and r["resultado"]["esporadica_e"]["nubes"][0]["alcanzable"]
    assert r["resultado"]["tropo"]["por_rumbo"] == {"N": "normal"} and {p for p, _ in llamadas} == {"/api/radio/es", "/api/radio/tropo"}
    assert not (await at.ejecutar(env, "vhf", {"lugar": "Premià de Mar", "banda": "10m"}))["ok"]
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "es", "banda": "2 m"})
    assert r["ok"] and r["tarjeta"]["alerta"]["params"]["banda"] == "2m" and r["tarjeta"]["alerta"]["nombre"] == "Es en 2m desde Premià de Mar"
    assert "vhf" in at.catalogo_texto()
