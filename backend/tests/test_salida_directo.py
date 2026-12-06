"""Paquete Q: salida en directo para la Live Activity (API, MCP y asistente)."""
from datetime import datetime, timezone

from meteoguilda import mcp_server, salida_directo as sd
from meteoguilda import assistant_tools as at
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401

AHORA = datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc)


def _ah(mm, racha=20, llueve=False):
    return {"actual": {"temp_c": 9.5, "viento_kmh": 12, "racha_kmh": racha}, "llueve_segun_estaciones": llueve, "frase": "x",
            "proximas_3h": [{"hora": h, "mm": v} for h, v in zip(["15:00", "15:15", "15:30", "15:45", "16:00"], mm)]}


def test_luz():
    s = sd.luz(41.55, 2.1, AHORA)
    assert not s["de_noche"] and 60 < s["minutos_luz"] < 180 and s["puesta"].startswith("2026-12-06T16")
    n = sd.luz(41.55, 2.1, datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc))
    assert n["de_noche"] and n["minutos_luz"] == 0 and n["puesta"].startswith("2026-12-07") and n["salida"].startswith("2026-12-07T07")
    m = sd.luz(41.55, 2.1, datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc))          # madrugada: antes del alba
    assert m["de_noche"] and m["minutos_luz"] == 0 and m["salida"].startswith("2026-12-06T07")


def test_avisos_verdes_fuera():
    av = [{"evento": "Aviso de temperaturas máximas de nivel verde", "severidad": "Minor", "nivel": 1},
          {"evento": "Aviso de vientos de nivel amarillo", "severidad": "Moderate", "nivel": 1}]
    assert [a["evento"] for a in sd.relevantes(av)] == ["Aviso de vientos de nivel amarillo"]


def test_componer_tranquilo_y_lluvia():
    sol = {"puesta": "2026-12-06T16:30+00:00", "minutos_luz": 150, "de_noche": False}
    r = sd.componer(_ah([0, 0, 0, 0]), sol, [], AHORA)
    assert r["nivel"] == "ok" and r["frase_corta"] == "Sin lluvia la próxima hora" and r["refrescar_en_min"] == 10
    r = sd.componer(_ah([0, 0, 0.4, 0.8]), sol, [], AHORA)
    assert r["nivel"] == "atencion" and r["lluvia"]["empieza"] == "15:30" and r["lluvia"]["proxima_hora_mm"] == 1.2
    assert r["frase_corta"] == "Lluvia hacia las 15:30"


def test_componer_rachas_avisos_y_llegada():
    sol = {"puesta": "2026-12-06T16:30+00:00", "minutos_luz": 30, "de_noche": False}
    av = [{"evento": "Vientos", "nivel": 3, "color": "naranja", "hasta": "2026-12-06T20:00+00:00", "zona": "Litoral"}]
    r = sd.componer(_ah([0] * 4, racha=80), sol, av, AHORA, datetime(2026, 12, 6, 17, 0, tzinfo=timezone.utc))
    assert r["nivel"] == "peligro" and r["frase_corta"].startswith("Aviso naranja")
    assert "Rachas de 80 km/h" in r["motivos"] and "Quedan 30 min de luz" in r["motivos"] and "Llegarás de noche" in r["motivos"]
    assert r["llegada"]["con_luz"] is False and r["llegada"]["margen_min"] == -30
    assert len(r["frase_corta"]) <= 60
    assert sd.componer(None, sol, av, AHORA)["lluvia"]["pasos"] == []


async def test_mcp(api_simulada):  # noqa: F811
    assert "outing_live" in {t.name for t in await mcp_server.mcp.list_tools()}
    await mcp_server.outing_live(lat=41.5, lon=2.1, until="2026-12-06T18:00Z")
    v = api_simulada.vistas[-1]
    assert v.url.path == "/api/salida/directo" and v.url.params["hasta"] == "2026-12-06T18:00Z"


async def test_asistente(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((path, kw.get("params")))
        return {"nivel": "ok", "frase_corta": "Todo tranquilo"}

    async def res(env, q):
        return {"name": q, "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub=None)
    r = await at.ejecutar(env, "salida_directo", {"lugar": "Montserrat", "hasta": "18:30"})
    assert r["ok"] and llamadas[-1][0] == "/api/salida/directo" and "T18:30" in llamadas[-1][1]["hasta"]


def test_avisos_para_punto_sin_verdes():
    from meteoguilda import avisos
    anillo = [(41.0, 2.0), (41.0, 2.5), (41.5, 2.5), (41.5, 2.0)]
    base = {"poligonos": [anillo], "nivel": 1}
    r = avisos.para_punto([{**base, "evento": "Aviso de temperaturas máximas de nivel verde", "severidad": "minor"},
                           {**base, "evento": "Aviso de vientos de nivel amarillo", "severidad": "moderate"}], 41.2, 2.2)
    assert [a["evento"] for a in r["avisos"]] == ["Aviso de vientos de nivel amarillo"]
