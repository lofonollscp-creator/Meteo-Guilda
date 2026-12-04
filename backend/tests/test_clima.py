"""Paquete G: ¿es normal este tiempo? Normales 1991-2020, anomalías, récords y racha seca (API, MCP y herramienta del asistente)."""
from datetime import date, timedelta

import pytest

from meteoguilda import clima, db, mcp_server
from meteoguilda import assistant_tools as at
from meteoguilda.cuota import peso
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def _archivo():
    t, tx, tn, pr = [], [], [], []
    d = date(1991, 1, 1)
    while d <= date(1993, 12, 31):
        t.append(d.isoformat())
        tx.append(19.0 + (d.year - 1991))           # 19, 20, 21
        tn.append(10.0)
        pr.append(3.0 if d.toordinal() % 3 == 0 else 0.0)
        d += timedelta(days=1)
    return {"time": t, "temperature_2m_max": tx, "temperature_2m_min": tn, "precipitation_sum": pr}


N = clima.normales_de(_archivo())
HOY = date(2031, 1, 20)


def _reciente():
    t, tx, tn, pr = [], [], [], []
    for i in range(-40, 7):
        d = HOY + timedelta(days=i)
        t.append(d.isoformat())
        tx.append(23.0)
        tn.append(13.0)
        pr.append(5.0 if i < -12 else 0.0)
    return {"utc_offset_seconds": 3600, "daily": {"time": t, "temperature_2m_max": tx, "temperature_2m_min": tn, "precipitation_sum": pr}}


def test_normales_y_records():
    d = clima.dia(N, date(2031, 1, 20))
    assert d["tmax"] == 20.0 and d["tmax_sd"] == pytest.approx(0.8, abs=0.05) and d["tmin"] == 10.0 and d["tmin_sd"] == 0.0
    assert d["record_max"] == {"c": 21.0, "anio": 1993} and d["record_min"] == {"c": 10.0, "anio": 1991}
    assert d["prob_lluvia"] == pytest.approx(0.33, abs=0.03) and d["lluvia_media_mm"] == pytest.approx(1.0, abs=0.1)
    assert N["dias"]["02-29"] == N["dias"]["02-28"] and N["anios"] == 3 and N["meses"]["01"][0] == pytest.approx(31, abs=2)
    assert N["periodo"] == "1991–2020" and len(N["dias"]) == 366


def test_categorias():
    assert clima.categoria(3.0, 0.8) == "excepcionalmente cálido" and clima.categoria(-1.0, 1.0) == "mucho más frío de lo normal"
    assert clima.categoria(0.2, 1.0) == "normal para la época" and clima.categoria(None, 1) == "sin dato" and clima.categoria(1.5, None) == "más cálido de lo normal"


def test_anomalia_hoy_mes_racha_y_anio():
    r = clima.anomalia(N, _reciente(), None, HOY)
    h = r["hoy"]
    assert h["tmax_c"] == 23.0 and h["anomalia_tmax_c"] == 3.0 and h["categoria"] == "excepcionalmente cálido" and h["bate_record"] and not h["bate_record_frio"]
    assert len(r["proximos"]) == 7 and r["proximos"][0]["fecha"] == "2031-01-20"
    assert r["mes"]["dias"] == 19 and r["mes"]["anomalia_c"] == 3.0
    assert r["ultimos_30"]["dias"] == 30 and r["ultimos_30"]["lluvia_mm"] == 90.0 and r["ultimos_30"]["lluvia_pct_normal"] >= 250
    assert r["racha_seca_dias"] == 12 and r["racha_seca_completa"]
    assert r["anio"]["completo"] and r["anio"]["lluvia_mm"] == 35.0 and r["anio"]["lluvia_pct_normal"] is not None
    assert r["frase"].startswith("Hoy, máxima de 23 °C: excepcionalmente cálido (+3.0 °C sobre la normal de 20 °C).")
    assert "Superaría el récord del día (21.0 °C en 1993)." in r["frase"] and "Enero va 3.0 °C más cálido" in r["frase"] and "12 días seguidos sin llover" in r["frase"]


def test_peso_de_los_historicos():
    url = ("https://archive-api.open-meteo.com/v1/archive?latitude=41.5&longitude=2.25&start_date=1991-01-01&end_date=2020-12-31"
           "&daily=temperature_2m_max,temperature_2m_min,precipitation_sum")
    assert peso(url) == pytest.approx(10958 / 14, abs=0.1)


def test_guardar_tope_y_cuota(cli, monkeypatch):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("TRUNCATE clima_normales")
    assert clima.guardadas(41.49, 2.36) is None
    clima._guardar(41.49, 2.36, N)
    assert clima.celda(41.49, 2.36) == (41.5, 2.25) and clima.guardadas(41.55, 2.3)["anios"] == 3        # misma celda de 0,25°
    assert clima.puede_calcular(lambda: {"porcentaje": {"dia": 10}}) == (True, None)
    ok, motivo = clima.puede_calcular(lambda: {"porcentaje": {"dia": 70}})
    assert not ok and "cuota" in motivo
    monkeypatch.setattr(clima, "MAX_NUEVAS_DIA", 1)
    assert not clima.puede_calcular()[0]


def test_api_202_y_luego_anomalia(cli, monkeypatch):  # noqa: F811
    with db.pool().connection() as con:
        con.execute("TRUNCATE clima_normales")
    clima._en_curso.clear()
    lanzadas = []

    async def calcular(http, lat, lon):
        lanzadas.append((lat, lon))
    monkeypatch.setattr(clima, "_calcular_en_segundo_plano", calcular)
    r = cli.get("/api/clima/anomalia", params={"lat": 41.49, "lon": 2.36})
    assert r.status_code == 202 and r.json()["pendiente"] and clima.celda(41.49, 2.36) in clima._en_curso
    assert cli.get("/api/clima/anomalia", params={"lat": 41.49, "lon": 2.36}).status_code == 202      # no lanza otra
    clima._guardar(41.49, 2.36, N)

    async def reciente(http, lat, lon):
        return _reciente()

    async def anio(http, lat, lon, hoy):
        return None
    monkeypatch.setattr(clima, "reciente", reciente)
    monkeypatch.setattr(clima, "lluvia_del_anio", anio)
    monkeypatch.setattr(clima, "_hoy_local", lambda rec: HOY)
    r = cli.get("/api/clima/anomalia", params={"lat": 41.49, "lon": 2.36})
    assert r.status_code == 200 and r.json()["hoy"]["bate_record"] and r.json()["ubicacion"]["celda"] == [41.5, 2.25]
    d = cli.get("/api/clima/dia", params={"lat": 41.49, "lon": 2.36, "fecha": "01-20"}).json()
    assert d["tmax"] == 20.0 and d["record_max"]["anio"] == 1993 and d["dia_del_calendario"] == "01-20"
    assert cli.get("/api/clima/dia", params={"lat": 41.49, "lon": 2.36, "fecha": "2028-02-29"}).json()["dia_del_calendario"] == "02-29"
    r = cli.get("/api/clima/dia", params={"lat": 41.49, "lon": 2.36, "fecha": "13-40"}, headers={"Accept-Language": "en"})
    assert r.status_code == 422 and r.json()["detail"] == "Invalid date: YYYY-MM-DD or MM-DD"


async def test_mcp_clima(api_simulada):  # noqa: F811
    await mcp_server.climate_anomaly(lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].url.path == "/api/clima/anomalia"
    await mcp_server.climate_day(lat=41.49, lon=2.36, date="08-15")
    assert api_simulada.vistas[-1].url.path == "/api/clima/dia" and api_simulada.vistas[-1].url.params["fecha"] == "08-15"


async def test_asistente_clima(monkeypatch):
    llamadas = []

    async def api(env, method, path, **kw):
        llamadas.append((path, kw.get("params")))
        if path == "/api/clima/dia":
            return {"tmax": 20.0}
        return {"frase": "Hoy…", "hoy": {}, "proximos": [], "ultimos_30": {}, "mes": {}, "anio": None, "racha_seca_dias": 3, "normales_mes": {},
                "periodo": "1991–2020", "nota": "", "fuente": "ERA5"}

    async def res(env, q):
        return {"name": "Premià de Mar", "lat": 41.49, "lon": 2.36}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub=None, casa={"name": "Premià de Mar", "lat": 41.49, "lon": 2.36})
    r = await at.ejecutar(env, "clima", {"lugar": "Premià de Mar"})
    assert r["ok"] and r["resultado"]["frase"] == "Hoy…" and "fuente" not in r["resultado"] and llamadas[-1][0] == "/api/clima/anomalia"
    r = await at.ejecutar(env, "clima", {"lugar": "Premià de Mar", "fecha": "08-15"})
    assert r["ok"] and llamadas[-1] == ("/api/clima/dia", {"lat": 41.49, "lon": 2.36, "fecha": "08-15"})
    assert "clima" in at.catalogo_texto()
