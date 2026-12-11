"""«Ahora» ajustado a lo que miden las estaciones oficiales cercanas, sin esperar a Meteocat, y contraste por altitud."""
import asyncio
import time
from datetime import datetime, timedelta, timezone

import httpx

from meteoguilda import ahora, contraste, sources

UTC = timezone.utc
T = datetime(2026, 12, 11, 22, 40, tzinfo=UTC)          # 23:40 locales


def _d(temp_ahora=5.6, elev=70.0):
    base = datetime(2026, 12, 11, 21, 0)                 # hora local (UTC+1): 20:00 UTC
    n = 24
    return {"utc_offset_seconds": 3600, "elevation": elev,
            "current": {"temperature_2m": temp_ahora, "apparent_temperature": temp_ahora - 2, "relative_humidity_2m": 80, "time": "2026-12-11T23:30"},
            "minutely_15": {"time": [(base + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)],
                            "precipitation": [0.0] * n, "temperature_2m": [5.6] * n, "relative_humidity_2m": [80] * n}}


def _est(**k):
    return {"nombre": "Girona", "fuente": "XEMA", "dist_km": 1, "alt_m": 72.0, "temp_c": 2.8, "humedad_pct": 100,
            "hora": "2026-12-11T21:30:00Z", "lluvia_1h_mm": 0.0} | k


def test_la_temperatura_de_ahora_se_ajusta_a_la_estacion_cercana():
    r = ahora.resumir(_d(), [_est()], T)["actual"]
    assert r["fuente"] == "estaciones" and r["temp_modelo_c"] == 5.6
    assert r["temp_c"] == 2.8 and r["sensacion_c"] == 0.8 and r["ajuste_c"] == -2.8
    assert r["humedad_pct"] == 100 and "Girona" in r["nota"] and "5.6" in r["nota"]


def test_estacion_lejos_de_altitud_o_no_oficial_no_cuenta():
    for e in (_est(alt_m=500.0), _est(dist_km=14), _est(fuente="APRS"), _est(hora="2026-12-11T19:00:00Z"), _est(alt_m=None)):
        r = ahora.resumir(_d(), [e], T)["actual"]
        assert r["fuente"] == "modelo" and r["temp_c"] == 5.6, e


def test_se_lleva_a_la_altitud_del_punto_y_pondera_por_cercania():
    # a 200 m más de altitud que el punto, 3,5 °C medidos equivalen a 3,5 + 1,3 = 4,8 °C en el punto
    m = ahora.medida(_d(), [_est(alt_m=270.0, temp_c=3.5)], T)
    assert m["dif_c"] == round(3.5 + 0.0065 * 200 - 5.6, 1)
    # la cercana manda: a 1 km −2,8 °C y a 10 km +1 °C → mucho más cerca de −2,8
    m = ahora.medida(_d(), [_est(), _est(nombre="Lejos", dist_km=10, temp_c=6.6)], T)
    assert -2.8 < m["dif_c"] < -2.5 and len(m["estaciones"]) == 2


def test_la_diferencia_se_acota():
    assert ahora.medida(_d(), [_est(temp_c=-5.0)], T)["dif_c"] == -ahora.MEDIDA_MAX_C


async def test_con_copia_reciente_responde_al_momento_y_renueva_detras(monkeypatch):
    k = (41.98, 2.82)
    ahora._cache[k] = (time.time() - 1200, {"actual": {"temp_c": 1.0}})
    llamado = asyncio.Event()

    async def calc(http, lat, lon, kk, ah):
        llamado.set()
        return {"actual": {"temp_c": 2.0}}
    monkeypatch.setattr(ahora, "_calcular", calc)
    t0 = time.perf_counter()
    r = await ahora.obtener(None, 41.98, 2.82)
    assert r["actual"]["temp_c"] == 1.0 and time.perf_counter() - t0 < 0.1
    await asyncio.wait_for(llamado.wait(), 1)
    ahora._cache.pop(k, None)


async def test_lecturas_de_meteocat_no_esperan_con_copia():
    sources._vivas = (time.time() - 1200, {("X1", "32"): [("2026-12-11T21:30:00.000", 3.0)]})
    lento = asyncio.Event()

    async def h(req):
        await lento.wait()
        return httpx.Response(200, json=[])
    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        t0 = time.perf_counter()
        v = await sources.lecturas_vivas(c)
        assert ("X1", "32") in v and time.perf_counter() - t0 < 0.1
        lento.set()
        await sources._vivas_tarea
    sources._vivas = (0, {})


def test_contraste_lleva_las_estaciones_a_la_altitud_del_lugar():
    ctx = {"ubicacion": {"altitud_m": 1000}, "tramos": [{"time": "2026-12-11T21:00", "confianza": "alta", "temp_c": {"mean": 5.0}}] * 3,
           "estaciones_cercanas": [{"temp_c": -2.4, "dist_km": 7, "alt_m": 2245, "fuente": "XEMA"},       # cumbre: fuera
                                   {"temp_c": 4.0, "dist_km": 3, "alt_m": 1200, "fuente": "XEMA"}]}       # 200 m más arriba: 4 + 1,3
    c = contraste.contrastar(ctx)
    assert c["estaciones"] == 1 and c["temp"]["obs"] == 5.3 and c["acuerdo"] == "alto"
