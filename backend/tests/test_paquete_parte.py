"""Paquete sin conexión (repetidores ligeros, resumen) y extras del parte del día (mejor actividad, luz barata)."""
from datetime import datetime, timezone

from meteoguilda import alertas, paquete


def test_repetidores_ligeros_sin_poligonos_y_por_distancia():
    reps = [{"id": 2, "callsign": "ED3ZAB", "freq_mhz": 145.6, "shift_khz": -600, "tone_hz": 77, "dist_km": 12.34, "coverage": "POLY…"},
            {"id": 1, "callsign": "ED3YAA", "freq_mhz": 438.7, "dist_km": 3.0, "lat": 41.5, "lon": 2.3}, "basura"]
    r = paquete.repetidores_ligeros(reps)
    assert [x["callsign"] for x in r] == ["ED3YAA", "ED3ZAB"] and r[1]["dist_km"] == 12.3 and "coverage" not in r[1]


def test_resumen_del_paquete():
    p = {"prevision": {"pronostico": {"resumen": "Sol y algo de viento. Más frío el jueves."}},
         "avisos": {"avisos": [{"severidad": "moderate"}, {"severidad": "minor"}]},
         "repetidores": [{"callsign": "ED3YAA", "dist_km": 3.0}], "fm": {"frecuencias": [{"mhz": 93.1}, {"mhz": 102.8}]}}
    t = paquete.resumen(p)
    assert t.startswith("Sol y algo de viento.") and "1 aviso oficial." in t and "ED3YAA a 3 km" in t and "2 frecuencias de FM" in t
    assert paquete.resumen({}) == "Paquete sin datos: revisa los errores."


def _paso(hora, t=18.0, lluvia=0.0, viento=2.0, racha=4.0):
    return {"time": hora, "temperature_2m": {"mean": t}, "precipitation": {"mean": lluvia}, "wind_speed_10m": {"mean": viento},
            "wind_gusts_10m": {"mean": racha, "max": racha}, "cloud_cover": {"mean": 10}, "cape": {"max": 0}}


def test_mejor_actividad_hoy():
    resumen = {"steps": [_paso(f"2026-12-07T{h:02d}:00") for h in range(6, 22, 3)] + [_paso("2026-12-08T09:00")], "models": ["a"]}
    m = alertas.mejor_actividad_hoy(resumen, "2026-12-07")
    assert m and m.startswith("mejor para ") and "/100)" in m
    assert alertas.mejor_actividad_hoy(resumen, "2026-12-09") is None


def test_luz_barata_hoy():
    ahora = datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)
    precios = [{"utc": f"2026-12-07T{h:02d}", "eur_kwh": 0.20 if h not in (13, 14) else 0.05} for h in range(9, 23)]
    t = alertas.luz_barata_hoy(precios, ahora)
    assert t == "luz más barata de 14:00 a 16:00 (0,05 €/kWh)"
    assert alertas.luz_barata_hoy([], ahora) is None
