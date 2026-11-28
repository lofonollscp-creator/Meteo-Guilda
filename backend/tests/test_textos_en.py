"""Inglés de los textos que redacta el backend con reglas (textos_en.py): mismos niveles, textos traducidos y nada de español suelto."""
import itertools

from meteoguilda import contraste, routing, salidas, textos_en
from tests.test_api import api, future_data  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def test_idioma_por_parametro_o_cabecera():
    assert textos_en.idioma(None) == "es" and textos_en.idioma("") == "es"
    assert textos_en.idioma("en") == "en" and textos_en.idioma("en-GB,en;q=0.9") == "en"
    assert textos_en.idioma("es-ES,en;q=0.8") == "es" and textos_en.idioma("fr") == "es"
    assert textos_en.idioma("en", "es") == "es" and textos_en.idioma(None, "en") == "en" and textos_en.idioma("en", "xx") == "en"


def _motivos_de_reglas() -> set[str]:
    """Todos los motivos que pueden salir de las reglas de rutas y salidas, con valores extremos de cada variable."""
    out: set[str] = set()
    for mode in ("foot", "car"):
        for gust, wind, rain, snow, temp, cape in itertools.product((0, 70, 120), (0, 50, 80), (0, 3, 9), (0, 0.6, 3), (-20, -3, 20, 33, 42), (0, 1000, 2000)):
            w = {"gust": gust / 3.6, "wind": wind / 3.6, "rain": rain, "snow": snow, "temp": temp, "cape": cape, "rh": 99, "cloud": 100, "iso": 500}
            for day in (True, False):
                out.update(routing.assess(mode, w, day)[1])
    for perfil in ("monte", "carretera"):
        for t, iso, ll, viento, racha, hora, noche in itertools.product((-12, -3, 1, 15), (900, 1500, 3000), (0, 2), (3, 40), (40, 80), (10, 15), (False, True)):
            m = {"temp_c": t, "viento_kmh": viento, "racha_kmh": racha, "lluvia_mm": ll, "nieve_cm": 0, "isocero_m": iso, "cape_jkg": 1500,
                 "nubes_pct": 100, "humedad_pct": 99}
            out.update(salidas.reglas_extra(perfil, m, 1600, hora, noche)[1])
    for ola, viento, racha, cape, ll, noche in itertools.product((0.3, 1.8, 3), (10, 40, 60), (20, 55, 70), (0, 900), (0, 0.5, 5), (False, True)):
        out.update(salidas._nivel_mar({"ola_m": ola, "viento_kmh": viento, "racha_kmh": racha, "cape_jkg": cape, "lluvia_mm": ll}, noche)[1])
    return out


def _equipo_de_reglas() -> set[str]:
    out: set[str] = set()
    motivos = ["Niebla probable: reduce la velocidad", "Cota de nieve (900 m) en la altitud del tramo (1600 m) con precipitación", "Tormentas posibles por la tarde"]
    for perfil in ("monte", "carretera", "mar"):
        for tmin, ll, racha, nieve, ola, noche, rep in itertools.product((-2, 15, 30), (0, 1), (10, 80), (0, 1), (0.2, 1.5), (False, True), (0, 3)):
            fila = {"meteo": {"temp_c": tmin, "lluvia_mm": ll, "racha_kmh": racha, "nieve_cm": nieve, "ola_m": ola}, "de_noche": noche, "motivos": motivos}
            out.update(salidas._equipo(perfil, [fila, {**fila, "meteo": {**fila["meteo"], "temp_c": tmin + 1}}], {"repetidores": rep}))
    return out


def test_todos_los_motivos_y_el_equipo_tienen_ingles():
    textos = _motivos_de_reglas() | _equipo_de_reglas()
    assert len(textos) > 40
    sin = sorted(s for s in textos if textos_en.frase(s) is None)
    assert sin == [], f"Textos de reglas sin inglés: {sin}"
    for s in routing.LEVEL_TXT + salidas.TEXTO:
        assert textos_en.frase(s)
    for ac in ("alto", "medio", "bajo"):        # notas del contraste con las estaciones
        ctx = {"tramos": [{"temp_c": {"mean": 10}, "viento_kmh": {"mean": 10}}],
               "estaciones_cercanas": [{"dist_km": 5, "temp_c": {"alto": 10, "medio": 12, "bajo": 15}[ac], "viento_kmh": 10}]}
        assert textos_en.frase(contraste.contrastar(ctx)["nota"])


def test_traducir_no_toca_el_original_ni_los_niveles_ni_lo_desconocido():
    orig = {"nivel": 2, "color": "rojo", "texto": "Desaconsejable", "lugar": "Lluvia", "motivos": ["Rachas de 95 km/h", "Algo nuevo"],
            "tramos_criticos": ["km 0–2.5: Rachas de 75 km/h: viento lateral (furgonetas, caravanas, motos), Tramo de noche"],
            "tramos": [{"motivos": ["Oleaje de 2.7 m (fuerte marejada)"], "nivel": 2}]}
    en = textos_en.traducir(orig, "en")
    assert orig["texto"] == "Desaconsejable" and orig["motivos"][0] == "Rachas de 95 km/h"          # copia, no modifica
    assert en["nivel"] == 2 and en["color"] == "rojo" and en["lugar"] == "Lluvia"                   # niveles y nombres, igual
    assert en["texto"] == "Not advisable" and en["motivos"] == ["Gusts of 95 km/h", "Algo nuevo"]
    assert en["tramos_criticos"] == ["km 0–2.5: Gusts of 75 km/h: crosswind (vans, caravans, motorbikes), Night-time stretch"]
    assert en["tramos"][0]["motivos"] == ["Waves of 2.7 m (rough)"]
    assert textos_en.traducir(orig, "es") is orig


def test_ruta_en_ingles_con_los_mismos_niveles(api):  # noqa: F811
    body = {"waypoints": [{"lat": 42.7, "lon": 0.8}, {"lat": 42.75, "lon": 0.9}], "mode": "foot"}
    es = api.post("/api/route", json=body, headers={"accept-language": "es"}).json()
    en = api.post("/api/route", json=body, headers={"accept-language": "en"}).json()
    assert en["nivel_global"] == es["nivel_global"] and [m.get("nivel") for m in en["muestras"]] == [m.get("nivel") for m in es["muestras"]]
    s_es, s_en = es["salida_por_tramos"], en["salida_por_tramos"]
    assert [t["nivel"] for t in s_en["tramos"]] == [t["nivel"] for t in s_es["tramos"]] and s_en["color"] == s_es["color"]
    assert "Water and some food" in s_en["equipo"] and "Agua y algo de comida" in s_es["equipo"]
    assert s_en["texto"] in ("Favourable", "Caution", "Not advisable") and s_en["nota"].startswith("Traffic light by rules")
    assert en["nivel_texto"] in ("Favourable", "Caution", "Not advisable")
    assert all(textos_en.frase(e) is None for e in s_en["equipo"])         # ya no queda nada en español que se pudiera traducir


def test_salidas_y_metricas_en_ingles(cli):  # noqa: F811
    r = cli.post("/api/salidas?idioma=en", json={"waypoints": [{"lat": 42.7, "lon": 0.8}, {"lat": 42.9, "lon": 1.0}], "perfil": "carretera"}).json()
    assert "Full tank and charged phone" in r["equipo"]
    m = cli.get("/api/verificacion/metricas", headers={"accept-language": "en-GB,en;q=0.9"}).json()
    assert m["metodo"].startswith("Each model's forecast 24 h ahead") and "ventanas" in m
    assert cli.get("/api/verificacion/metricas").json()["metodo"].startswith("Previsión de cada modelo")
