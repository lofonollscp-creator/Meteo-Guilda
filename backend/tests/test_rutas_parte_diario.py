"""Paquete B: rutas reales desde GPX, parte de salida compartible y diario de salidas (API, MCP y herramientas del asistente)."""
from datetime import datetime, timedelta, timezone

from meteoguilda import assistant_tools as at
from meteoguilda import db, diario, mcp_server, partes, routing, rutas_guardadas, verif
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

GPX = """<?xml version="1.0"?><gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk><name>Bresca circular</name><trkseg>
<trkpt lat="42.700" lon="0.800"><ele>1000</ele></trkpt><trkpt lat="42.710" lon="0.810"><ele>1100</ele></trkpt>
<trkpt lat="42.720" lon="0.830"><ele>1250</ele></trkpt><trkpt lat="42.730" lon="0.850"><ele>1300</ele></trkpt>
</trkseg></trk></gpx>"""


def _limpia():
    with db.pool().connection() as con:
        for t in ("rutas_guardadas", "diario", "partes"):
            con.execute(f"DELETE FROM {t} WHERE sub = 'qa'")  # noqa: S608


def test_importar_gpx_y_planificar_con_la_traza_real(cli, monkeypatch):  # noqa: F811
    _limpia()
    r = cli.post("/api/rutas/gpx", json={"gpx": GPX})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["nombre"] == "Bresca circular" and d["puntos"] == 4 and d["distancia_km"] > 3 and not d["sustituida"]
    assert cli.post("/api/rutas/gpx", json={"gpx": GPX, "modo": "foot"}).json()["sustituida"]           # mismo nombre: la sustituye
    lista = cli.get("/api/rutas").json()
    fila = next(x for x in (lista["rutas"] if isinstance(lista, dict) else lista) if x["id"] == d["id"])
    assert fila["tiene_traza"] and fila["distancia_km"] == d["distancia_km"]
    assert rutas_guardadas.por_nombre("qa", "bresca")["id"] == d["id"]

    async def sin_valhalla(*a, **k):
        raise AssertionError("con traza no se pide la ruta a Valhalla")
    monkeypatch.setattr(routing, "valhalla_route", sin_valhalla)
    res = cli.post("/api/route", json={"ruta_id": d["id"]}).json()
    assert abs(res["distancia_km"] - d["distancia_km"]) < 0.05 and res["muestras"]
    assert cli.post("/api/salidas", json={"ruta_id": d["id"]}).json()["ruta"] == "Bresca circular"
    assert cli.post("/api/rutas/gpx", json={"gpx": "<gpx><roto"}).status_code == 422
    assert cli.post("/api/route", json={"ruta_id": 999999}).status_code == 404


def test_hora_limite():
    sal = datetime(2031, 6, 1, 8, tzinfo=timezone.utc)
    t, motivo = partes.hora_limite(sal, 300, datetime(2031, 6, 1, 19, 30, tzinfo=timezone.utc))
    assert t == sal + timedelta(minutes=180) and "60 %" in motivo                                         # sobra luz: manda el tiempo
    t, motivo = partes.hora_limite(sal, 300, datetime(2031, 6, 1, 12, tzinfo=timezone.utc))
    assert t == datetime(2031, 6, 1, 9, 0, tzinfo=timezone.utc) and "luz" in motivo                      # ocaso 12:00 − 150 − 30 min


def test_parte_de_salida_publico_y_caduca(cli):  # noqa: F811
    _limpia()
    salida = (datetime.now(timezone.utc) + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0).isoformat()
    body = {"waypoints": [{"lat": 42.7, "lon": 0.8, "nombre": "Aparcamiento"}, {"lat": 42.75, "lon": 0.9, "nombre": "Cima"}],
            "salida": salida, "grupo": "Los del sábado", "plan_b": "Si llueve, vamos al refugio", "titulo": "Cima del sábado"}
    r = cli.post("/api/partes", json=body)
    assert r.status_code == 201, r.text
    d = r.json()
    p = d["parte"]
    assert d["enlace"].endswith(f"/api/parte/{d['token']}") and d["caduca_en_dias"] == 7
    assert p["titulo"] == "Cima del sábado" and p["grupo"] == "Los del sábado" and p["plan_b"]["texto"].startswith("Si llueve")
    assert p["salida_hhmm"] and p["llegada_hhmm"] and p["hora_limite"] and p["tabla"] and p["nivel_texto"] in ("Favorable", "Precaución", "Desaconsejable")
    assert p["avisos_disponibles"] is False                                                               # sin clave de AEMET lo dice
    h = cli.get(f"/api/parte/{d['token']}")
    assert h.status_code == 200 and h.headers["content-type"].startswith("text/html") and "Cima del sábado" in h.text
    assert "default-src 'none'" in h.headers["content-security-policy"] and h.headers["x-robots-tag"] == "noindex"
    assert cli.get(f"/api/parte/{d['token']}?formato=json").json()["titulo"] == "Cima del sábado"
    assert cli.get("/api/partes").json()["partes"][0]["token"] == d["token"]
    assert cli.delete(f"/api/parte/{d['token']}").json()["ok"]
    assert cli.get(f"/api/parte/{d['token']}").status_code == 404
    assert cli.get("/api/parte/no-existe", headers={"Accept-Language": "en"}).json()["detail"].startswith("That trip briefing")
    with db.pool().connection() as con:                                                                   # caducado = no existe
        con.execute("INSERT INTO partes (token, sub, datos, caduca) VALUES ('viejo', 'qa', '{}', now() - interval '1 minute')")
    assert cli.get("/api/parte/viejo").status_code == 404


def test_diario_previsto_frente_a_medido_y_limites(cli, monkeypatch):  # noqa: F811
    _limpia()
    # una salida futura con ruta guardada: guarda lo previsto a la hora de paso
    rid = cli.post("/api/rutas/gpx", json={"gpx": GPX}).json()["id"]
    ini = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    f = cli.post("/api/diario", json={"nombre": "Bresca", "inicio": ini, "ruta_id": rid})
    assert f.status_code == 201, f.text
    f = f.json()
    assert f["con_prevision"] and f["puntos"][0]["previsto"]["temp_c"] is not None
    assert cli.post(f"/api/diario/{f['id']}/repaso").status_code == 409                                  # aún no ha empezado

    # una salida pasada con lo previsto ya apuntado y una baliza APRS que midió más racha y más frío
    t = (datetime.now(timezone.utc) - timedelta(hours=3)).replace(microsecond=0)
    prev = {"temp_c": 10.0, "viento_kmh": 10.0, "racha_kmh": 20.0, "lluvia_mm": 0.0}
    m = [{"lat": 42.7, "lon": 0.8, "t": t.isoformat(), "meteo": prev}, {"lat": 42.72, "lon": 0.83, "t": (t + timedelta(hours=1)).isoformat(), "meteo": prev}]
    g = cli.post("/api/diario", json={"nombre": "Pasada", "inicio": t.isoformat(), "muestras": m, "valoracion": 2, "vuelta": True}).json()
    with db.pool().connection() as con:
        for k in range(2):
            con.execute("INSERT INTO obs (callsign, ts, geom, temp_c, wind_ms, gust_ms, rain_1h_mm) VALUES "
                        "(%s, %s, ST_SetSRID(ST_MakePoint(0.81, 42.71), 4326)::geography, 5, 4, 15, 0)", ["EA3MET", t + timedelta(hours=k, minutes=10)])

    async def sin_oficiales(*a, **k):
        return []
    monkeypatch.setattr(verif, "_oficiales", sin_oficiales)
    r = cli.post(f"/api/diario/{g['id']}/repaso").json()
    rep = r["repaso"]
    assert rep["comparados"] == 2 and rep["dif_temp_c"] == -5.0 and rep["racha_medida_kmh"] == 54
    assert "más frío" in rep["veredicto"] and "más fuertes" in rep["veredicto"]
    assert r["puntos"][0]["medido"]["estaciones"] == 1
    assert cli.get("/api/diario").json()["salidas"][0]["repasada"] in (True, False)

    # valoraciones -> límites
    assert cli.patch(f"/api/diario/{f['id']}", json={"valoracion": 5}).json()["valoracion"] == 5
    lim = cli.get("/api/diario/limites").json()
    assert lim["salidas_valoradas"] == 2 and lim["racha_problema_desde_kmh"] == 20 and lim["buenas"] == 1
    assert cli.patch(f"/api/diario/{f['id']}", json={}).status_code == 422
    assert cli.delete(f"/api/diario/{g['id']}").json()["ok"] and cli.get(f"/api/diario/{g['id']}").status_code == 404
    assert diario.borrar_de("qa") == 1


def test_comparar_sin_estaciones():
    assert diario.comparar([{"previsto": {"temp_c": 3}}])["comparados"] == 0
    ok = diario.comparar([{"previsto": {"temp_c": 10, "racha_kmh": 30, "lluvia_mm": 0}, "medido": {"temp_c": 10.5, "racha_kmh": 35, "lluvia_mm": 0}}])
    assert ok["veredicto"].startswith("La previsión acertó")


async def test_mcp_rutas_parte_y_diario(api_simulada):  # noqa: F811
    await mcp_server.import_gpx(ctx=_ctx("sub-ana"), gpx=GPX)
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/rutas/gpx" and req.headers["x-act-as"] == "sub-ana"
    await mcp_server.create_trip_briefing(ctx=_ctx(None), waypoints=[{"lat": 42.7, "lon": 0.8}, {"lat": 42.8, "lon": 0.9}], group="Club")
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/partes" and "x-act-as" not in req.headers                              # sin cuenta también
    await mcp_server.plan_route(ctx=_ctx("sub-ana"), route_id=7)
    assert api_simulada.vistas[-1].headers["x-act-as"] == "sub-ana"
    await mcp_server.log_outing(ctx=_ctx("sub-ana"), name="Bresca", start_iso="2031-01-05T08:00:00Z", rating=4)
    assert api_simulada.vistas[-1].url.path == "/api/diario"
    await mcp_server.review_outing(ctx=_ctx("sub-ana"), outing_id=3)
    assert api_simulada.vistas[-1].url.path == "/api/diario/3/repaso"
    await mcp_server.my_outdoor_limits(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/diario/limites"


async def test_asistente_ruta_guardada_parte_y_diario(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((method, path, kw))
        if path == "/api/route":
            return {"modo": "foot", "distancia_km": 8.2, "muestras": []}
        if path == "/api/partes":
            return {"enlace": "https://guilda.test/api/parte/abc", "caduca_en_dias": 7,
                    "parte": {"titulo": "Bresca", "nivel": 1, "salida_hhmm": "08:00", "hora_limite": "11:00", "tramos_criticos": []}}
        if path == "/api/diario/limites":
            return {"resumen": ["Disfrutaste con rachas previstas de hasta 40 km/h"]}
        raise AssertionError(path)
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(rutas_guardadas, "por_nombre", lambda sub, n: {"id": 7, "nombre": "Bresca circular"} if "bresca" in n.lower() else None)
    monkeypatch.setattr(rutas_guardadas, "de_persona", lambda sub: [{"nombre": "Bresca circular"}])
    env = at.Entorno(app=None, http=None, sub="sub-ana")
    r = await at.ejecutar(env, "ruta", {"ruta_guardada": "Bresca"})
    assert r["ok"] and llamadas[-1][2]["json"]["ruta_id"] == 7 and llamadas[-1][2]["cuenta"] is True and r["lugar"] == "Bresca circular"
    r = await at.ejecutar(env, "ruta", {"ruta_guardada": "Montserrat"})
    assert not r["ok"] and "Bresca circular" in r["error"]
    r = await at.ejecutar(env, "parte_salida", {"ruta_guardada": "bresca", "grupo": "Club", "salida": "2031-01-05T08:00:00Z"})
    assert r["ok"] and r["tarjeta"]["tipo"] == "parte" and r["tarjeta"]["enlace"].endswith("/abc") and "público" in r["resultado"]["nota"]
    assert llamadas[-1][2]["json"]["grupo"] == "Club"
    r = await at.ejecutar(env, "diario_salidas", {"accion": "limites"})
    assert r["ok"] and "40 km/h" in r["resultado"]["resumen"][0]
    sin = await at.ejecutar(at.Entorno(app=None, http=None), "diario_salidas", {"accion": "lista"})
    assert not sin["ok"]
    assert "parte_salida" in at.catalogo_texto() and "diario_salidas" in at.catalogo_texto()
