"""Modo «Strava»: formatos de ruta (GPX, KML, TCX, GeoJSON, KMZ), importar por texto o enlace, recorridos grabados con estadísticas,
GPX de vuelta y «guardar como ruta» (API, MCP y herramientas del asistente)."""
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from meteoguilda import assistant_tools as at
from meteoguilda import db, formatos_ruta, mcp_server, recorridos, rutas_guardadas
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

KML_LINEA = """<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document><Placemark><name>Camí de ronda</name>
<LineString><coordinates>3.300,41.900,10 3.310,41.905,20 3.320,41.910,35</coordinates></LineString></Placemark></Document></kml>"""

KML_TRACK = """<kml xmlns="http://www.opengis.net/kml/2.2" xmlns:gx="http://www.google.com/kml/ext/2.2"><Document><Placemark><name>Wikiloc</name>
<gx:Track><when>2024-05-01T08:00:00Z</when><when>2024-05-01T08:10:00Z</when><gx:coord>1.0 42.0 900</gx:coord><gx:coord>1.01 42.01 950</gx:coord>
</gx:Track></Placemark></Document></kml>"""

TCX = """<TrainingCenterDatabase xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"><Activities><Activity Sport="Running">
<Lap><Track><Trackpoint><Time>2024-05-01T08:00:00Z</Time><Position><LatitudeDegrees>41.5</LatitudeDegrees><LongitudeDegrees>2.1</LongitudeDegrees></Position>
<AltitudeMeters>100</AltitudeMeters></Trackpoint><Trackpoint><Time>2024-05-01T08:05:00Z</Time><Position><LatitudeDegrees>41.51</LatitudeDegrees>
<LongitudeDegrees>2.1</LongitudeDegrees></Position><AltitudeMeters>110</AltitudeMeters></Trackpoint></Track></Lap></Activity></Activities></TrainingCenterDatabase>"""

GEOJSON = '{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"name":"Komoot"},"geometry":{"type":"LineString","coordinates":[[2.0,41.0,5],[2.01,41.01,8]]}}]}'


def _limpia():
    with db.pool().connection() as con:
        for t in ("recorridos", "rutas_guardadas"):
            con.execute(f"DELETE FROM {t} WHERE sub = 'qa'")  # noqa: S608


def _caminata(inicio: datetime, km: float = 3.0, parada_min: int = 10) -> list[dict]:
    """A 5 km/h hacia el norte, un punto por minuto, subiendo 10 m por minuto; a mitad, una parada."""
    pts, t, lat = [], inicio, 42.0
    paso = 5 / 60 / 111.2                     # grados de latitud por minuto a 5 km/h
    n = round(km / (5 / 60))
    for i in range(n + 1):
        pts.append({"lat": lat, "lon": 1.0, "ele": 1000 + 10 * i, "t": t})
        if i == n // 2:
            for _ in range(parada_min):
                t += timedelta(minutes=1)
                pts.append({"lat": lat, "lon": 1.0, "ele": 1000 + 10 * i, "t": t})
        lat += paso
        t += timedelta(minutes=1)
    return pts


def test_formatos():
    g = formatos_ruta.leer(KML_LINEA)
    assert g["formato"] == "kml" and g["nombre"] == "Camí de ronda" and len(g["puntos"]) == 3 and g["puntos"][2]["ele"] == 35
    k = formatos_ruta.leer(KML_TRACK)
    assert k["puntos"][1]["t"].startswith("2024-05-01T08:10") and k["puntos"][1]["ele"] == 950
    t = formatos_ruta.leer(TCX)
    assert t["formato"] == "tcx" and t["puntos"][0]["lat"] == 41.5 and t["puntos"][1]["ele"] == 110
    j = formatos_ruta.leer(GEOJSON)
    assert j["formato"] == "geojson" and j["nombre"] == "Komoot" and len(j["puntos"]) == 2
    for malo, msg in (("hola", "Formato no reconocido"), ("<gpx><roto", "GPX válido"), ('{"type":"Point","coordinates":[1,2]}', "al menos dos")):
        with pytest.raises(ValueError, match=msg):
            formatos_ruta.leer(malo)
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("doc.kml", KML_LINEA)
    assert "Camí de ronda" in rutas_guardadas.texto_de_bytes(buf.getvalue())


def test_estadisticas_descuentan_paradas():
    ini = datetime(2024, 5, 1, 8, tzinfo=timezone.utc)
    est = recorridos.estadisticas(_caminata(ini))
    assert abs(est["distancia_km"] - 3.0) < 0.1
    assert est["tiempo_total_s"] == 46 * 60 and est["tiempo_movimiento_s"] == 36 * 60        # 10 min de parada fuera
    assert est["ritmo_min_km"] == "12:00" and est["velocidad_kmh"] == 5.0
    assert est["desnivel_positivo_m"] == 360 and est["desnivel_negativo_m"] == 0 and est["altitud_max_m"] == 1360
    assert [p["km"] for p in est["parciales"]] == [1, 2, 3][:len(est["parciales"])] and all(p["ritmo"] == "12:00" for p in est["parciales"])
    sin_t = recorridos.estadisticas([{k: v for k, v in p.items() if k != "t"} for p in _caminata(ini)])
    assert sin_t["tiempo_total_s"] is None and sin_t["distancia_km"] > 2.9


def test_pausa_no_cuenta_el_salto():
    """Tras pausar la grabación, lo andado en pausa (el salto al primer punto nuevo) no suma distancia ni movimiento."""
    ini = datetime(2024, 5, 1, 8, tzinfo=timezone.utc)
    pts = [{"lat": 41.0 + i * 0.001, "lon": 2.0, "t": ini + timedelta(seconds=60 * i)} for i in range(5)]
    tras = [{"lat": 41.02 + i * 0.001, "lon": 2.0, "t": ini + timedelta(seconds=600 + 60 * i)} for i in range(5)]
    tras[0]["pausa"] = True
    est = recorridos.estadisticas(pts + tras)
    assert abs(est["distancia_km"] - 8 * 0.1112) < 0.01 and est["tiempo_movimiento_s"] == 8 * 60
    traza = recorridos._compacta(pts + tras)
    assert len(traza[5]) == 5 and len(traza[4]) == 4
    gpx = recorridos.gpx({"inicio": ini, "traza": traza, "nombre": "x", "deporte": "pie"})
    assert gpx.count("<trkseg>") == 2
    leido = formatos_ruta.leer(gpx)["puntos"]
    assert leido[5].get("pausa") and not any(p.get("pausa") for p in leido[:5] + leido[6:])


def test_api_recorridos(cli):  # noqa: F811
    _limpia()
    ini = datetime(2020, 6, 1, 7, tzinfo=timezone.utc)         # antiguo: no consulta estaciones
    puntos = [{**p, "t": p["t"].isoformat()} for p in _caminata(ini)]
    r = cli.post("/api/recorridos", json={"puntos": puntos})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["nombre"] == "Caminata matinal" and d["deporte"] == "pie" and d["ritmo_min_km"] == "12:00" and d["parciales"] and d["tiempo"] is None
    lista = cli.get("/api/recorridos").json()
    assert lista["recorridos"][0]["id"] == d["id"] and "traza" not in lista["recorridos"][0] and "año" in lista["totales"]
    uno = cli.get(f"/api/recorridos/{d['id']}").json()
    assert uno["traza"][0][3] == 0 and uno["traza"][-1][3] == 46 * 60 and uno["parciales"]
    g = cli.get(f"/api/recorridos/{d['id']}/gpx")
    assert g.status_code == 200 and "<trkpt" in g.text and "2020-06-01T07:46:00Z" in g.text and g.headers["content-type"].startswith("application/gpx")
    assert cli.patch(f"/api/recorridos/{d['id']}", json={"nombre": "Subida al Montseny"}).json()["nombre"] == "Subida al Montseny"
    ruta = cli.post(f"/api/recorridos/{d['id']}/ruta", json={}).json()
    assert ruta["nombre"] == "Subida al Montseny" and ruta["distancia_km"] > 2.9
    assert cli.get(f"/api/recorridos/{d['id']}").json()["ruta_id"] == ruta["id"]
    t = cli.post("/api/recorridos", json={"texto": KML_TRACK, "deporte": "carrera"})
    assert t.status_code == 201 and t.json()["nombre"] == "Wikiloc" and t.json()["tiempo_total_s"] == 600
    assert cli.post("/api/recorridos", json={"puntos": puntos[:1]}).status_code == 422
    assert cli.delete(f"/api/recorridos/{d['id']}").json()["ok"]
    assert cli.get(f"/api/recorridos/{d['id']}").status_code == 404


def test_importar_ruta(cli, monkeypatch):  # noqa: F811
    _limpia()
    r = cli.post("/api/rutas/importar", json={"texto": KML_LINEA})
    assert r.status_code == 201, r.text
    assert r.json()["nombre"] == "Camí de ronda" and r.json()["formato"] == "kml"
    assert cli.post("/api/rutas/gpx", json={"gpx": GEOJSON}).json()["nombre"] == "Komoot"          # el endpoint viejo también lee otros formatos
    w = cli.post("/api/rutas/importar", json={"url": "https://es.wikiloc.com/rutas-senderismo/bresca-123"})
    assert w.status_code == 422 and "Wikiloc" in w.json()["detail"] and "GPX" in w.json()["detail"]
    assert cli.post("/api/rutas/importar", json={"url": "http://127.0.0.1/ruta.gpx"}).status_code == 422
    assert cli.post("/api/rutas/importar", json={"url": "ftp://x.test/r.gpx"}).status_code == 422
    assert cli.post("/api/rutas/importar", json={}).status_code == 422


    async def bajada(http, url):
        assert url == "https://rutas.test/camino.kml"
        return KML_LINEA
    monkeypatch.setattr(rutas_guardadas, "bajar", bajada)
    r = cli.post("/api/rutas/importar", json={"url": "https://rutas.test/camino.kml", "nombre": "Por enlace"})
    assert r.status_code == 201 and r.json()["nombre"] == "Por enlace"


async def test_mcp_recorridos(api_simulada):  # noqa: F811
    await mcp_server.import_route(ctx=_ctx("sub-ana"), url="https://rutas.test/a.gpx")
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/rutas/importar" and req.headers["x-act-as"] == "sub-ana"
    await mcp_server.my_recorded_activities(ctx=_ctx("sub-ana"))
    assert api_simulada.vistas[-1].url.path == "/api/recorridos"
    await mcp_server.save_activity_as_route(ctx=_ctx("sub-ana"), activity_id=4)
    assert api_simulada.vistas[-1].url.path == "/api/recorridos/4/ruta"
    await mcp_server.upload_recorded_activity(ctx=_ctx("sub-ana"), text=TCX)
    assert api_simulada.vistas[-1].url.path == "/api/recorridos"


async def test_asistente_recorridos(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((method, path, kw))
        if path == "/api/recorridos":
            return {"totales": {"semana": {"recorridos": 2, "km": 12.5}}, "recorridos": [{"id": 9, "nombre": "Caminata matinal"}]}
        if path == "/api/recorridos/9":
            return {"id": 9, "nombre": "Caminata matinal", "distancia_km": 6.1, "traza": [[1, 2, 3, 0]]}
        if path == "/api/recorridos/9/ruta":
            return {"id": 3, "nombre": "Caminata matinal"}
        if path == "/api/rutas/importar":
            return {"id": 5, "nombre": "Bresca", "formato": "gpx"}
        raise AssertionError(path)
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(recorridos, "ultimo", lambda sub, nombre=None: {"id": 9, "nombre": "Caminata matinal"})
    env = at.Entorno(app=None, http=None, sub="sub-ana")
    r = await at.ejecutar(env, "recorridos", {"accion": "lista"})
    assert r["ok"] and r["resultado"]["totales"]["semana"]["km"] == 12.5
    r = await at.ejecutar(env, "recorridos", {"accion": "ver"})
    assert r["ok"] and "traza" not in r["resultado"] and r["lugar"] == "Caminata matinal"
    r = await at.ejecutar(env, "recorridos", {"accion": "como_ruta"})
    assert r["ok"] and llamadas[-1][1] == "/api/recorridos/9/ruta"
    r = await at.ejecutar(env, "importar_ruta", {"url": "https://rutas.test/b.gpx"})
    assert r["ok"] and llamadas[-1][2]["json"]["url"] == "https://rutas.test/b.gpx" and llamadas[-1][2]["cuenta"] is True
    sin = await at.ejecutar(at.Entorno(app=None, http=None), "recorridos", {})
    assert not sin["ok"]
    assert "recorridos" in at.catalogo_texto() and "importar_ruta" in at.catalogo_texto()
