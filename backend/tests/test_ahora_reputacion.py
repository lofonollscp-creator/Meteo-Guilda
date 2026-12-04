"""«Ahora» (lluvia cada 15 min con frase por reglas) y reputación de las balizas APRS."""
from datetime import datetime, timedelta, timezone

from meteoguilda import ahora, qc, reputacion
from meteoguilda.aprs import WeatherObs

UTC = timezone.utc


def _d(mm: list[float]):
    base = datetime(2026, 12, 5, 17, 0)
    return {"utc_offset_seconds": 3600, "current": {"temperature_2m": 9.5, "weather_code": 61, "is_day": 0, "time": "2026-12-05T17:00"},
            "minutely_15": {"time": [(base + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M") for i in range(len(mm))], "precipitation": mm}}


def test_frases():
    t = datetime(2026, 12, 5, 16, 5, tzinfo=UTC)          # 17:05 locales
    assert ahora.resumir(_d([0.0] * 16), [], t)["frase"] == "Sin lluvia en las próximas 3 horas."
    r = ahora.resumir(_d([0, 0, 0.3, 0.4, 0.2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]), [], t)
    assert r["frase"] == "Lluvia débil a partir de las 17:30, hasta las 18:15 (≈ 0.9 mm en 3 h)." and len(r["proximas_3h"]) == 12
    llueve = [{"nombre": "Cabrils", "lluvia_1h_mm": 1.2, "dist_km": 3, "fuente": "XEMA", "hora": "2026-12-05T16:00:00Z"}]
    r = ahora.resumir(_d([0.5, 0.5, 3.0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]), llueve, t)
    assert r["llueve_segun_estaciones"] is True and r["frase"] == "Llueve (fuerte) y debería parar hacia las 17:45."
    assert r["estaciones"][0]["nombre"] == "Cabrils" and r["actual"]["temp_c"] == 9.5
    assert "parar pronto" in ahora.resumir(_d([0.0] * 14), llueve, t)["frase"]


def test_reputacion_detecta_congelada_al_sol_y_desviada():
    base = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    filas = []
    pos = {"BUENA1": (41.50, 2.30), "BUENA2": (41.52, 2.33), "BUENA3": (41.48, 2.35), "SOL": (41.51, 2.31), "MAL": (41.49, 2.32), "PARADA": (41.50, 2.34)}
    for i in range(48):
        h = base + timedelta(hours=i)
        dia = 10 <= (h.hour + 1) % 24 <= 17
        normal = 8 + (6 if dia else 0) + (i % 3) * 0.1
        for c, (la, lo) in pos.items():
            t = {"SOL": normal + (5 if dia else 0.3), "MAL": normal - 4.5, "PARADA": 12.0}.get(c, normal + (hash(c) % 3) * 0.1)
            filas.append({"callsign": c, "h": h, "t": t, "lat": la, "lon": lo})
    r = reputacion.evaluar(filas, {c: 50.0 for c in pos})
    assert r["SOL"]["estado"] == "al_sol" and r["SOL"]["sesgo_dia_c"] >= 4
    assert r["MAL"]["estado"] == "desviada" and r["MAL"]["sesgo_c"] <= -4
    assert r["PARADA"]["estado"] == "congelada"
    assert all(r[c]["estado"] == "ok" for c in ("BUENA1", "BUENA2", "BUENA3"))


def test_qc_excluye_las_de_mala_reputacion():
    obs = [WeatherObs("A", 41.5, 2.3, temp_c=10), WeatherObs("B", 41.51, 2.3, temp_c=10.5), WeatherObs("C", 41.5, 2.31, temp_c=30)]
    f = qc.quality_flags(obs, {"C": "al_sol"})
    assert f == {"A": "ok", "B": "ok", "C": "al_sol"}
    assert qc.quality_flags(obs)["C"] == "ok"                 # sin vecinas suficientes no es «outlier»: por eso hace falta la reputación


def test_textos_nuevos_en_ingles():
    from meteoguilda import postproceso, textos_en
    assert textos_en.frase("Lluvia débil a partir de las 17:30, hasta las 18:15 (≈ 0.9 mm en 3 h).") == "Light rain from 17:30 until 18:15 (≈ 0.9 mm in 3 h)."
    assert textos_en.frase("Lluvia fuerte ya (≈ 6.1 mm en 3 h).") == "Heavy rain now (≈ 6.1 mm in 3 h)."
    assert textos_en.frase("Llueve (moderada) y debería parar hacia las 19:00.") == "Raining (moderate); it should stop around 19:00."
    assert textos_en.frase("Lluvia muy fuerte durante las próximas 3 h (≈ 40.2 mm).") == "Very heavy rain for the next 3 h (≈ 40.2 mm)."
    est = {"sesgos": {"icon_seamless": {0: 1, 6: 1, 12: 1, 18: 1}}, "neff": {"icon_seamless": 9}, "error_tipico": {"icon_seamless": 1}, "pesos": None}
    assert textos_en.frase(postproceso.resumen(est)["metodo"]).startswith("Each model's bias")
    postproceso._control["x"] = {"guilda": 1.5, "media": 1.1, "n": 20, "pausado": True}
    assert textos_en.frase(postproceso.resumen_pausa("x")["metodo"]).startswith("Correction paused")
    for m in (ahora.resumir(_d([0.0] * 14), [])["metodo"],):
        assert textos_en.frase(m) is not None
