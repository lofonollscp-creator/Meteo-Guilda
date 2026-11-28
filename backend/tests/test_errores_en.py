"""Errores del backend en inglés (Accept-Language / ?idioma=en) y lectura de IA de /api/forecast/ai en el idioma de la interfaz."""
import httpx

from meteoguilda import ai, errores_en, main
from tests.test_api import api  # noqa: F401  (Open-Meteo simulado)
from tests.test_v04 import cli  # noqa: F401  (cliente con BD, MG_QA y clave de cifrado)

EN = {"Accept-Language": "en"}


def test_traduccion_de_mensajes():
    assert errores_en.traducir("Indica place o lat+lon") == "Give place or lat+lon"
    assert errores_en.traducir("Máximo 20 rutas guardadas; borra alguna antes") == "Maximum 20 saved routes; delete one first"
    assert errores_en.traducir("La IA no ha respondido: La clave de API no es válida o ha caducado") == \
        "The AI did not respond: The API key is invalid or has expired"
    assert errores_en.traducir("Fuente de modelos no disponible: timeout") == "Weather model source unavailable: timeout"
    assert errores_en.traducir("Algo que no está en la tabla") == "Algo que no está en la tabla"   # lo desconocido sale tal cual
    assert errores_en.traducir(None) is None
    assert errores_en.traducir("El umbral de rachas debe estar entre 20 y 250 km/h") == "The gust threshold must be between 20 and 250 km/h"
    assert errores_en.traducir("El umbral de aviso oficial debe estar entre 1 y 3 nivel") == "The official warning threshold must be between 1 and 3 level"


def test_cada_variable_de_umbral_tiene_nombre_en_ingles():
    from meteoguilda import alertas, reglas
    for nom, *_ in list(reglas.VARIABLES.values()) + list(alertas.VARIABLES_METEO.values()):
        assert nom.lower() in errores_en.VARIABLES_EN, nom


def test_todos_los_mensajes_fijos_de_httpexception_tienen_traduccion():
    """Cada `HTTPException(nnn, "texto fijo")` del backend tiene versión inglesa (para no olvidar los nuevos)."""
    import re
    from pathlib import Path
    faltan = set()
    for f in Path(main.__file__).parent.glob("*.py"):
        for t in re.findall(r'HTTPException\(\d{3}, "([^"{]+)"', f.read_text()):
            if errores_en.traducir(t) == t:
                faltan.add(t)
    assert not faltan, faltan


def test_422_en_ingles_y_en_espanol(cli):  # noqa: F811
    r = cli.get("/api/forecast")
    assert r.status_code == 422 and r.json()["detail"] == "Indica place o lat+lon"
    r = cli.get("/api/forecast", headers=EN)
    assert r.status_code == 422 and r.json()["detail"] == "Give place or lat+lon"
    assert cli.get("/api/forecast?idioma=en").json()["detail"] == "Give place or lat+lon"
    assert cli.get("/api/forecast?idioma=es", headers=EN).json()["detail"] == "Indica place o lat+lon"   # el parámetro manda
    assert cli.get("/api/forecast?place=no-existe", headers={"Accept-Language": "en-GB,en;q=0.9"}).json()["detail"] == "Unknown place"
    r = cli.get("/api/activity?activity=surf&lat=42.7&lon=0.9", headers=EN)                               # ValueError de un módulo
    assert r.status_code == 422 and r.json()["detail"].startswith("Unknown activity. Options:")


def test_502_en_ingles(cli, monkeypatch):  # noqa: F811
    async def cae(*a, **k):
        raise httpx.ConnectError("sin red")
    monkeypatch.setattr(main, "build_forecast", cae)
    main._forecasts.clear()
    r = cli.get("/api/forecast?lat=10.5&lon=10.5", headers=EN)
    assert r.status_code == 502 and r.json()["detail"] == "Weather model source unavailable: sin red"
    r = cli.get("/api/forecast?lat=10.5&lon=10.5")
    assert r.status_code == 502 and r.json()["detail"] == "Fuente de modelos no disponible: sin red"


def test_lectura_de_ia_en_el_idioma_de_la_interfaz_y_cache_por_idioma(cli, monkeypatch):  # noqa: F811
    sistemas = []

    async def gen(ctx, client, api_key=None, system=ai.SYSTEM, trim=True, cfg=None):
        sistemas.append(system)
        en = "inglés" in system
        return ai.AIForecast(resumen=("Clear skies all day, light wind." if en else "Cielo despejado todo el día, viento flojo."), confianza="alta"), "m"
    monkeypatch.setattr(ai, "generate", gen)
    main._ai.clear()
    q = "/api/forecast/ai?lat=42.71&lon=0.91"
    es = cli.get(q).json()
    assert es["origen"] == "ia" and es["pronostico"]["resumen"].startswith("Cielo") and len(sistemas) == 1
    assert cli.get(q + "&solo_cache=1", headers=EN).json() == {"origen": "pendiente"}   # la española no se sirve en inglés
    en = cli.get(q, headers=EN).json()
    assert en["pronostico"]["resumen"].startswith("Clear") and len(sistemas) == 2 and "inglés" in sistemas[1]
    assert "inglés" not in sistemas[0]
    # cada idioma tiene su caché: no se vuelve a llamar a la IA y no se cruzan
    assert cli.get(q, headers=EN).json()["pronostico"]["resumen"].startswith("Clear")
    assert cli.get(q).json()["pronostico"]["resumen"].startswith("Cielo")
    assert cli.get(q + "&solo_cache=1&idioma=en").json()["pronostico"]["resumen"].startswith("Clear")
    assert len(sistemas) == 2


def test_si_la_ia_falla_el_aviso_y_el_resumen_salen_en_ingles(cli, monkeypatch):  # noqa: F811
    async def falla(ctx, client, api_key=None, system=ai.SYSTEM, trim=True, cfg=None):
        falla.last_why = "Los modelos gratuitos están saturados ahora mismo (límite de uso de OpenRouter)."
        return None
    monkeypatch.setattr(ai, "generate", falla)
    main._ai.clear()
    r = cli.get("/api/forecast/ai?lat=42.72&lon=0.92", headers=EN).json()
    assert r["origen"] == "reglas"
    assert r["aviso"] == ("The free models are overloaded right now (OpenRouter usage limit). "
                          "Showing the automatic summary; try again in a few minutes.")
    r = cli.get("/api/forecast/ai?lat=42.72&lon=0.92").json()
    assert r["aviso"].startswith("Los modelos gratuitos") and "inténtalo" in r["aviso"]
