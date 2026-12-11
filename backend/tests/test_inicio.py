"""Inicio en un viaje: reparte cada consulta interna en su sección, deja pasar la cookie y aísla los fallos."""
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from meteoguilda import inicio


def _app():
    app = FastAPI()
    app.include_router(inicio.router)
    vistas = []

    @app.get("/api/me/settings")
    async def ajustes(request: Request):
        vistas.append(request.headers.get("cookie"))
        return {"email": "x"}

    @app.get("/api/places")
    async def lugares():
        return [{"id": "premia"}]

    @app.get("/api/forecast")
    async def prev(place: str | None = None, lat: float | None = None, lon: float | None = None, name: str | None = None, refresh: bool = False):
        return {"donde": place or f"{lat},{lon}", "refresh": refresh}

    @app.get("/api/forecast/ai")
    async def ia(place: str | None = None, lat: float | None = None, lon: float | None = None, solo_cache: bool = False):
        assert solo_cache
        return {"origen": "pendiente"}

    @app.get("/api/astro")
    async def astro(lat: float, lon: float):
        return {"orto": "07:59"}

    @app.get("/api/avisos")
    async def avisos(lat: float, lon: float):
        raise HTTPException(503, "AEMET no responde")

    @app.get("/api/mar")
    async def mar(lat: float, lon: float):
        return {"disponible": False}

    @app.get("/api/precision")
    async def precision(lat: float, lon: float):
        return {"ok": True}

    @app.get("/api/air")
    async def aire(lat: float, lon: float):
        return {"actual": {"aqi": 20}}

    @app.get("/api/ahora")
    async def ahora(lat: float, lon: float):
        return {"actual": {"temp_c": 2.8, "fuente": "estaciones"}}

    @app.get("/api/activity")
    async def act(activity: str, lat: float, lon: float):
        return {"actividad": activity, "ventanas": [{"puntuacion": 80}]}

    return app, vistas


def test_inicio_reparte_secciones_y_aisla_fallos():
    app, vistas = _app()
    c = TestClient(app)
    body = {"casa": {"id": "casa", "lat": 41.49, "lon": 2.36, "name": "Premià"}, "refrescar": True,
            "lugares": [{"id": "pl.1", "place": "garos"}, {"id": "x", "lat": 42.7, "lon": 0.8}], "actividades": ["dron", "playa", "inventada"]}
    r = c.post("/api/inicio", json=body, cookies={"mg_session": "abc"}).json()
    assert r["ajustes"] == {"email": "x"} and r["mis_lugares"] == [{"id": "premia"}]
    assert r["casa"]["prevision"] == {"donde": "41.49,2.36", "refresh": True} and r["casa"]["ia"]["origen"] == "pendiente"
    assert r["casa"]["astro"]["orto"] == "07:59" and r["casa"]["mar"] == {"disponible": False}
    assert set(r["casa"]["actividades"]) == {"dron", "playa"}
    assert r["lugares"]["pl.1"]["prevision"]["donde"] == "garos" and r["lugares"]["x"]["prevision"]["refresh"] is False
    assert "casa.avisos" in r["errores"] and "503" in r["errores"]["casa.avisos"]
    assert r["casa"]["aire"]["actual"]["aqi"] == 20 and r["lugares"]["x"]["aire"]["actual"]["aqi"] == 20 and "aire" not in r["lugares"]["pl.1"]
    assert r["casa"]["ahora"]["actual"]["fuente"] == "estaciones"
    assert r["consultas"] == 2 + 2 + 1 + 1 + 4 + 2 + 2 + 3 and vistas == ["mg_session=abc"]


def test_inicio_minimo():
    app, _ = _app()
    r = TestClient(app).post("/api/inicio", json={"ajustes": False}).json()
    assert r["consultas"] == 0 and r["casa"] == {"actividades": {}} and r["lugares"] == {} and r["errores"] == {}


def test_precalentar_solo_con_cuota_holgada():
    assert inicio.puede_precalentar({"porcentaje": {"dia": 20}})
    assert not inicio.puede_precalentar({"porcentaje": {"dia": 75}})
    assert not inicio.puede_precalentar({"frenado": True, "porcentaje": {"dia": 1}})
