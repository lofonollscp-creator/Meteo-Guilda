"""Paquete C: observaciones de las personas y modo activación SOTA/POTA (API, MCP y herramientas del asistente)."""
import base64
from datetime import date, datetime, timezone

import pytest

from meteoguilda import activacion, db, main, mcp_server, reportes
from meteoguilda import assistant_tools as at
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401

# JPEG mínimo: SOI, APP0 (JFIF), APP1 (Exif con «GPS»), DQT, SOS + datos, EOI
APP0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
APP1 = b"\xff\xe1\x00\x0eExif\x00\x00GPS!xx"
DQT = b"\xff\xdb\x00\x04\x00\x01"
SOS = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\x12\x34\x56" + b"\xff\xd9"
JPEG = b"\xff\xd8" + APP0 + APP1 + DQT + SOS


def _data_url(b: bytes, mime="image/jpeg") -> str:
    return f"data:{mime};base64," + base64.b64encode(b).decode()


def test_quitar_metadatos_de_la_foto():
    limpio = reportes.quitar_metadatos(JPEG)
    assert b"Exif" not in limpio and b"GPS" not in limpio and limpio == b"\xff\xd8" + APP0 + DQT + SOS
    with pytest.raises(ValueError):
        reportes.quitar_metadatos(b"\x89PNG....")


def test_observaciones_enviar_ver_foto_y_borrar(cli):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("DELETE FROM reportes")
    r = cli.post("/api/observaciones", json={"tipo": "granizo", "intensidad": 3, "texto": "Del tamaño de garbanzos", "lat": 41.49321, "lon": 2.36087,
                                             "foto": _data_url(JPEG)})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["tipo_texto"] == "Granizo" and d["lat"] == 41.49 and d["mia"] and d["foto"] == f"/api/observaciones/{d['id']}/foto"
    cli.post("/api/observaciones", json={"tipo": "lluvia", "lat": 41.5, "lon": 2.37})
    v = cli.get("/api/observaciones", params={"lat": 41.49, "lon": 2.36, "km": 10}).json()
    assert len(v["observaciones"]) == 2 and "granizo (1)" in v["resumen"] and "lluvia (1)" in v["resumen"] and "nieve" in v["tipos"]
    assert cli.get("/api/observaciones", params={"lat": 42.5, "lon": 0.5, "km": 10}).json()["observaciones"] == []      # lejos
    f = cli.get(d["foto"])
    assert f.status_code == 200 and f.headers["content-type"] == "image/jpeg" and b"Exif" not in f.content
    assert cli.post("/api/observaciones", json={"tipo": "tornado", "lat": 41.5, "lon": 2.37}).status_code == 422
    r = cli.post("/api/observaciones", json={"tipo": "nieve", "lat": 41.5, "lon": 2.37, "foto": _data_url(b"\x89PNG", "image/png")}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "The photo must be a JPEG"
    assert len(cli.get("/api/observaciones/mias").json()["observaciones"]) == 2
    assert cli.delete(f"/api/observaciones/{d['id']}").json()["ok"]
    assert cli.delete(f"/api/observaciones/{d['id']}").status_code == 404
    assert cli.get(d["foto"]).status_code == 404
    with db.pool().connection() as con:                                            # tope diario
        for _ in range(reportes.MAX_DIA):
            con.execute("INSERT INTO reportes (sub, tipo, lat, lon, geom) VALUES ('qa', 'nubes', 0, 0, ST_SetSRID(ST_MakePoint(0, 0), 4326)::geography)")
    assert cli.post("/api/observaciones", json={"tipo": "nubes", "lat": 0, "lon": 0}).status_code == 429
    assert reportes.borrar_de("qa") >= reportes.MAX_DIA


CSV = """SOTA Summits List (Date=04/12/2026)
SummitCode,AssociationName,RegionName,SummitName,AltM,AltFt,GridRef1,GridRef2,Longitude,Latitude,Points,BonusPoints,ValidFrom,ValidTo,ActivationCount,ActivationDate,ActivationCall
EA3/BC-099,Spain - Catalunya,Barcelona,"Turó de Prova",1706,5597,2.43,41.77,2.43,41.77,8,0,01/10/2010,31/12/2099,10,,
EA3/BC-098,Spain - Catalunya,Barcelona,"Cim Lluny",900,2952,2.9,41.9,2.9,41.9,2,0,01/10/2010,31/12/2099,0,,
EA3/BC-097,Spain - Catalunya,Barcelona,"Ja no val",800,2600,2.44,41.78,2.44,41.78,1,0,01/10/2010,30/06/2011,0,,
"""


def test_lista_sota_y_cerca(pg):
    filas = activacion.parse_sota(CSV, date(2026, 12, 4))
    assert [f[0] for f in filas] == ["EA3/BC-099", "EA3/BC-098"] and filas[0][1] == "Turó de Prova" and filas[0][4] == 1706
    assert activacion.guardar(filas, "sota") == 2
    c = activacion.sota_cerca(41.76, 2.42, 20)
    assert c[0]["ref"] == "EA3/BC-099" and c[0]["dist_km"] < 2 and c[0]["locator"].startswith("JN11") and len(c) == 1
    assert activacion.por_nombre("prova")[0]["ref"] == "EA3/BC-099"


def test_informe_de_activacion(cli, monkeypatch):  # noqa: F811
    activacion.guardar(activacion.parse_sota(CSV, date(2026, 12, 4)), "sota")
    monkeypatch.setattr(activacion, "asegurar_sota", lambda http: False)
    lugares = cli.get("/api/activacion/cerca", params={"lat": 41.76, "lon": 2.42, "programa": "sota"}).json()["lugares"]
    assert lugares[0]["ref"] == "EA3/BC-099"
    assert cli.get("/api/activacion/cerca", params={"lat": 0, "lon": 0, "q": "Cim Ll"}).json()["lugares"][0]["ref"] == "EA3/BC-098"

    async def ventanas(request, lat, lon, modo):
        return {"tramos": [{"desde": "2031-01-05T09:00:00+00:00", "total": 82, "mejor": "hf", "campo": {"nivel": 0, "motivos": []}},
                           {"desde": "2031-01-05T12:00:00+00:00", "total": 30, "mejor": "sat", "campo": {"nivel": 2, "motivos": ["Lluvia fuerte"]}}],
                "solar": {"kp": 2, "sfi": 160}, "ubicacion": {"altitud_m": 700}, "aviso": "Orientativo."}

    async def campo(request, lat, lon):
        return {"horas": [{"t": "2031-01-05T09:00:00+00:00", "temp_c": 8.0, "racha_kmh": 45, "lluvia_mm": 0.6, "motivos": []}]}
    monkeypatch.setattr(main, "radio_ventanas", ventanas)
    monkeypatch.setattr(main, "portable_window", campo)
    r = cli.get("/api/activacion", params={"ref": "ea3/bc-099"}).json()
    assert r["lugar"]["nombre"] == "Turó de Prova" and "05/01 a las 09:00 UTC" in r["veredicto"] and "HF" in r["veredicto"]
    assert r["temp_cumbre_c"][0] == pytest.approx(1.5)                 # 8 °C a 700 m → 1706 m
    assert any("Abrigo" in m for m in r["material"]) and any("Tirantes extra" in m for m in r["material"]) and any("Impermeable" in m for m in r["material"])
    assert "4 contactos" in r["reglas"] and r["mejor_tramo"]["total"] == 82
    assert cli.get("/api/activacion", params={"ref": "NADA"}).status_code == 404
    assert cli.get("/api/activacion").status_code == 422


def test_construir_sin_buen_tramo():
    r = activacion.construir({"programa": "pota", "lat": 41, "lon": 2}, {"tramos": [{"desde": "2031-01-05T09:00:00+00:00", "total": 10}]}, [],
                             datetime(2031, 1, 5, tzinfo=timezone.utc))
    assert r["veredicto"].startswith("Ningún tramo") and "10 contactos" in r["reglas"] and r["temp_cumbre_c"] is None


async def test_mcp_observaciones_y_activacion(api_simulada):  # noqa: F811
    await mcp_server.report_observation(ctx=_ctx("sub-ana"), kind="niebla", lat=41.5, lon=2.3, intensity=2)
    req = api_simulada.vistas[-1]
    assert req.url.path == "/api/observaciones" and req.method == "POST" and req.headers["x-act-as"] == "sub-ana"
    await mcp_server.get_user_reports(lat=41.5, lon=2.3, hours=12)
    assert api_simulada.vistas[-1].url.params["horas"] == "6"
    await mcp_server.find_activation_spots(lat=41.5, lon=2.3, program="sota")
    assert api_simulada.vistas[-1].url.path == "/api/activacion/cerca"
    await mcp_server.plan_activation(reference="EA3/BC-001")
    assert api_simulada.vistas[-1].url.params["ref"] == "EA3/BC-001"


async def test_asistente_reportar_y_activacion(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((path, kw.get("params")))
        if path == "/api/activacion":
            return {"lugar": {"ref": kw["params"]["ref"], "nombre": "Turó de Prova"}, "veredicto": "Mejor tramo: 05/01 a las 09:00 UTC", "material": ["Abrigo"],
                    "hoy": [], "temp_cumbre_c": [1.0, 3.5, None]}
        raise AssertionError(path)
    monkeypatch.setattr(at, "_api", api)
    env = at.Entorno(app=None, http=None, sub="sub-ana", casa={"name": "Premià de Mar", "lat": 41.4932, "lon": 2.3609})
    r = await at.ejecutar(env, "reportar", {"tipo": "Granizo", "intensidad": 5})
    assert r["ok"] and r["tarjeta"]["accion"] == "observacion" and r["tarjeta"]["observacion"] == {"tipo": "granizo", "lat": 41.4932, "lon": 2.3609, "intensidad": 3}
    assert not (await at.ejecutar(env, "reportar", {"tipo": "tornado"}))["ok"]
    r = await at.ejecutar(env, "activacion", {"ref": "ea3/bc-099"})
    assert r["ok"] and llamadas[-1] == ("/api/activacion", {"ref": "EA3/BC-099"}) and r["resultado"]["temp_cumbre_min_max_24h"] == [1.0, 3.5]
    r = await at.ejecutar(env, "activacion", {"lugar": "ES-0140"})
    assert r["ok"] and llamadas[-1][1] == {"ref": "ES-0140"}
    assert "reportar" in at.catalogo_texto() and "activacion" in at.catalogo_texto()
