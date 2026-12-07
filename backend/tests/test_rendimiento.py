"""Rendimiento: percentiles, rutas por plantilla, Server-Timing y frase en llano."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meteoguilda import rendimiento as rd


def _limpia():
    rd._muestras.clear()
    rd._pendiente.clear()


def test_percentiles_y_orden_por_p95():
    _limpia()
    for ms in [100] * 18 + [3000, 4000]:
        rd.anotar("GET /api/forecast", ms)
    for ms in [50] * 10:
        rd.anotar("GET /api/air", ms)
    rs = rd.rutas()
    assert rs[0]["ruta"] == "GET /api/forecast" and rs[0]["p50_ms"] == 100 and rs[0]["p95_ms"] >= 3000 and rs[0]["max_ms"] == 4000
    assert rs[1] == {"ruta": "GET /api/air", "n": 10, "p50_ms": 50, "p95_ms": 50, "max_ms": 50}
    assert "GET /api/forecast" in rd.frase(rs, []) and "peor 5 %" in rd.frase(rs, [])


def test_middleware_mide_por_plantilla_y_pone_server_timing():
    _limpia()
    app = FastAPI()
    app.middleware("http")(rd.medir)

    @app.get("/api/diario/{sid}")
    async def uno(sid: int):
        return {"sid": sid}

    @app.get("/api/health")
    async def salud():
        return {"ok": True}

    c = TestClient(app)
    for i in range(3):
        r = c.get(f"/api/diario/{i}")
        assert r.status_code == 200 and r.headers["server-timing"].startswith("app;dur=")
    c.get("/api/health")
    c.get("/api/no-existe")
    assert set(rd._muestras) == {"GET /api/diario/{sid}"} and len(rd._muestras["GET /api/diario/{sid}"]) == 3


def test_frase_con_app_y_sin_datos():
    _limpia()
    assert "Aún no hay" in rd.frase([], [])
    t = rd.frase([], [{"build": "26", "hoy_red_ms": 1800, "hoy_disco_ms": 300, "arranque_ms": 900}])
    assert "build 26" in t and "1.8 s con red" in t and "0.3 s desde lo guardado" in t and "0.9 s" in t


def test_metricas_app_valida_limites():
    m = rd.MetricasApp(version="1.0", build="26", hoy_datos_ms=1200, hoy_cache=False, peticiones=4)
    assert m.origen == "app" and m.arranque_ms is None


def test_etag_y_304():
    app = FastAPI()
    app.middleware("http")(rd.etag)

    @app.get("/api/datos")
    async def datos():
        return {"a": 1}

    @app.post("/api/datos")
    async def escribir():
        return {"ok": True}

    c = TestClient(app)
    r = c.get("/api/datos")
    et = r.headers["etag"]
    assert r.status_code == 200 and et.startswith('W/"') and r.headers["cache-control"] == "private, no-cache" and r.json() == {"a": 1}
    r2 = c.get("/api/datos", headers={"if-none-match": et})
    assert r2.status_code == 304 and r2.content == b"" and r2.headers["etag"] == et
    assert "etag" not in c.post("/api/datos").headers
