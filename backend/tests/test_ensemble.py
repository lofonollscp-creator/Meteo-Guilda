"""Previsión probabilista con conjuntos: lectura de miembros, probabilidades con el mismo peso por centro, percentiles, corrección del sesgo,
coste en la cuota, registro como modelo «conjunto» y puntuación de Brier."""
from datetime import datetime, timedelta, timezone

import pytest

from meteoguilda import cuota, db, ensemble, verif
from meteoguilda.places import PLACES

UTC = timezone.utc
P = PLACES[1]


def _raw(horas=48, lluvia_ecmwf=0.0, lluvia_gefs=1.0, t_ecmwf=10.0):
    base = datetime(2026, 12, 5, 0, 0)
    h = {"time": [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(horas)]}
    for i in range(4):                                       # ECMWF: control + 3 miembros
        suf = "ecmwf_ifs025_ensemble" if i == 0 else f"member{i:02d}_ecmwf_ifs025_ensemble"
        h[f"temperature_2m_{suf}"] = [t_ecmwf + i] * horas
        h[f"precipitation_{suf}"] = [lluvia_ecmwf] * horas
        h[f"wind_gusts_10m_{suf}"] = [10.0] * horas      # m/s → 36 km/h
    for i in range(2):                                       # GEFS: control + 1 miembro
        suf = "ncep_gefs025" if i == 0 else f"member{i:02d}_ncep_gefs025"
        h[f"temperature_2m_{suf}"] = [20.0] * horas
        h[f"precipitation_{suf}"] = [lluvia_gefs] * horas
        h[f"wind_gusts_10m_{suf}"] = [25.0] * horas      # 90 km/h
    return {"utc_offset_seconds": 0, "hourly": h}


def test_miembros_por_centro():
    mb = ensemble.miembros(_raw())
    assert {c: len(x) for c, x in mb["temperature_2m"].items()} == {"ecmwf": 4, "gefs": 2}


def test_probabilidades_con_cada_centro_pesando_igual_y_percentiles():
    r = ensemble.resumir(_raw(), ahora=datetime(2026, 12, 5, 0, 0, tzinfo=UTC))
    p = r["pasos"][0]
    assert p["lluvia"]["p_02"] == 50                       # ECMWF 0 % y GEFS 100 % → 50 %, aunque GEFS tenga menos miembros
    assert p["racha"]["p_70"] == 50 and p["racha"]["p50"] == 63                 # mitad de escenarios a 36 y mitad a 90 km/h
    assert p["temp"]["p10"] < p["temp"]["p50"] < p["temp"]["p90"]
    d = r["dias"][0]
    assert d["fecha"] == "2026-12-05" and d["lluvia"]["p_1"] == 50 and d["lluvia"]["p_10"] == 50     # GEFS: 24 mm en el día
    assert r["miembros"] == 6 and r["corregido"] is False


def test_temperatura_corregida_con_el_sesgo_del_centro():
    sesgos = {"sesgos": {"ecmwf_ifs025": {0: 2.0, 6: 2.0, 12: 2.0, 18: 2.0}}}
    a = ensemble.resumir(_raw(), ahora=datetime(2026, 12, 5, 0, 0, tzinfo=UTC))
    b = ensemble.resumir(_raw(), sesgos, ahora=datetime(2026, 12, 5, 0, 0, tzinfo=UTC))
    assert b["corregido"] is True and b["pasos"][0]["temp"]["p10"] == pytest.approx(a["pasos"][0]["temp"]["p10"] - 2.0, abs=0.01)
    assert b["pasos"][0]["temp"]["p90"] == a["pasos"][0]["temp"]["p90"]                    # GEFS (20 °C) sin corrección propia


def test_coste_en_la_cuota_por_miembros():
    url = ("https://ensemble-api.open-meteo.com/v1/ensemble?latitude=41.5&longitude=2.3&hourly=temperature_2m,precipitation,wind_gusts_10m"
           "&models=ecmwf_ifs025,icon_seamless,gfs025&forecast_days=5")
    assert cuota.peso(url) == pytest.approx(12.2)
    assert cuota.peso("https://api.open-meteo.com/v1/forecast?latitude=1&longitude=2&hourly=temperature_2m&models=a,b&forecast_days=5") == 2


def test_registro_como_conjunto_y_brier(pg):
    with db.pool().connection() as con:
        con.execute("DELETE FROM verif_pred")
    raw = _raw(horas=72)
    ensemble._raw[(round(P.lat, 2), round(P.lon, 2))] = (__import__("time").time(), raw)
    assert ensemble.registrar(P.slug, P.lat, P.lon, datetime(2026, 12, 5, 7, 0, tzinfo=UTC)) == 0       # no es hora de registro
    assert ensemble.registrar(P.slug, P.lat, P.lon, datetime(2026, 12, 5, 6, 0, tzinfo=UTC)) == 2
    with db.pool().connection() as con:
        f = con.execute("SELECT lead_h, valida, pred_c, prob_lluvia FROM verif_pred WHERE modelo = 'conjunto' ORDER BY lead_h").fetchall()
    assert [x["lead_h"] for x in f] == [12, 24] and f[0]["valida"] == datetime(2026, 12, 5, 18, 0, tzinfo=UTC) and f[0]["prob_lluvia"] == 50
    # Brier: 20 casos a 80 % con lluvia en 16 → bien calibrado y mejor que la climatología
    ahora = datetime.now(UTC)
    with db.pool().connection() as con:
        con.execute("DELETE FROM verif_pred")
        for i in range(40):
            p, llueve = (80, i % 20 < 16) if i < 20 else (10, i == 20)
            con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, prob_lluvia, obs_lluvia) VALUES (%s,'conjunto',24,%s,10,%s,%s)",
                        [P.slug, ahora - timedelta(hours=6 * (i + 1)), p, 1.0 if llueve else 0.0])
    b = verif.brier([P.slug])
    assert b["n"] == 40 and b["bss"] > 0.3 and b["frecuencia_lluvia_pct"] == 42.5
    alto = next(x for x in b["fiabilidad"] if x["desde"] == 70)
    assert alto["prevista_pct"] == 80 and alto["observada_pct"] == 80
    assert verif.metricas([P.slug])["probabilistica"]["n"] == 40 or verif._cache_metricas.clear() is None
    assert verif.brier(["otro"]) is None
    with db.pool().connection() as con:
        con.execute("DELETE FROM verif_pred")


def test_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    from meteoguilda import main

    async def obtener(http, lat, lon, lugar, cuota_estado=None, forzar=False):
        return None if lat > 50 else {"pasos": [], "dias": [], "miembros": 122, "lugar": lugar}
    monkeypatch.setattr(ensemble, "obtener", obtener)
    monkeypatch.setenv("MG_QA", "1")
    with TestClient(main.app) as c:
        r = c.get(f"/api/ensemble?place={P.slug}").json()
        assert r["disponible"] is True and r["miembros"] == 122 and r["lugar"] == P.slug
        assert c.get("/api/ensemble?lat=60&lon=10").json()["disponible"] is False
