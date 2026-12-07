"""Verificación representativa (estaciones de altitud parecida, reducción a la altitud del lugar, archivo para reverificar) y postproceso de la
temperatura (sesgo por hora del día con contracción, pesos por varianza del error, previsión «Guilda» verificada como un modelo más)."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from meteoguilda import db, openmeteo, postproceso, sources, verif
from meteoguilda.places import PLACES

UTC = timezone.utc
P = PLACES[0]


def _limpia():
    with db.pool().connection() as con:
        con.execute("DELETE FROM verif_pred")
    postproceso._cache.clear()


def _filas(modelo, sesgo_por_hora: dict[int, float], dias: int, ruido: float = 0.0):
    ahora = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    out = []
    for d in range(dias):
        for h, b in sesgo_por_hora.items():
            v = (ahora - timedelta(days=d + 1)).replace(hour=h)
            out.append({"modelo": modelo, "valida": v, "e": b + (ruido if (d + h) % 2 else -ruido)})
    return out


# ---------- postproceso: cálculo puro ----------
def test_sesgo_por_hora_y_contraccion():
    est = postproceso.calcular(_filas("icon_seamless", {0: 0.0, 6: -1.0, 12: 3.0, 18: 1.0}, 20))
    s = est["sesgos"]["icon_seamless"]
    assert 2.5 < s[12] <= 3.0 and -1.0 <= s[6] < -0.6                                       # con 20 días se fía casi del todo
    poco = postproceso.calcular(_filas("icon_seamless", {0: 0.0, 6: -1.0, 12: 3.0, 18: 1.0}, 3))
    assert poco is not None and abs(poco["sesgos"]["icon_seamless"][12]) < s[12] - 0.3        # con 3 días corrige menos
    assert postproceso.calcular(_filas("icon_seamless", {12: 3.0}, 2)) is None              # 2 comparaciones: nada


def test_correccion_acotada_y_pesos_por_varianza():
    filas = (_filas("icon_seamless", {0: 9.0, 6: 9.0, 12: 9.0, 18: 9.0}, 20)
             + _filas("gfs_seamless", {0: 1.0, 6: 1.0, 12: 1.0, 18: 1.0}, 20, ruido=3.0)
             + _filas("ecmwf_ifs025", {0: 0.0, 6: 0.0, 12: 0.0, 18: 0.0}, 20, ruido=0.6))
    est = postproceso.calcular(filas)
    assert est["sesgos"]["icon_seamless"][0] == postproceso.MAX_CORRECCION                    # nunca más de ±5 °C
    w = est["pesos"]
    assert w["ecmwf_ifs025"] > 1 > w["gfs_seamless"]                                       # el ruidoso pesa menos que el fino
    assert all(postproceso.PESO_MIN <= x <= postproceso.PESO_MAX for x in w.values())
    assert postproceso.calcular(filas[:80])["pesos"] is None                                  # con un solo modelo no hay pesos


def test_interpolacion_entre_horas():
    s = {0: 0.0, 6: 6.0, 12: 0.0, 18: -6.0}
    assert postproceso.sesgo_en(s, 3) == 3.0 and postproceso.sesgo_en(s, 6) == 6.0 and postproceso.sesgo_en(s, 21) == -3.0
    assert postproceso.sesgo_en(s, 23.5) == pytest.approx(-0.5)                              # de las 18 a las 00 (circular)


def test_corregir_resta_el_sesgo_a_la_hora_utc_y_no_toca_lo_demas():
    raw = {"utc_offset_seconds": 3600, "hourly": {"time": ["2026-12-01T01:00", "2026-12-01T13:00"],
           "temperature_2m_icon_seamless": [5.0, 15.0], "temperature_2m_gfs_seamless": [6.0, None],
           "wind_speed_10m_icon_seamless": [3.0, 3.0]}}
    est = {"sesgos": {"icon_seamless": {0: 1.0, 6: 1.0, 12: 2.0, 18: 1.0}}, "pesos": None}
    c = postproceso.corregir(raw, est)
    assert c["hourly"]["temperature_2m_icon_seamless"] == [4.0, 13.0]                      # 00 y 12 UTC
    assert c["hourly"]["temperature_2m_gfs_seamless"] == [6.0, None]                        # sin datos de ese modelo: igual
    assert c["hourly"]["wind_speed_10m_icon_seamless"] == [3.0, 3.0]
    assert raw["hourly"]["temperature_2m_icon_seamless"] == [5.0, 15.0]                     # el original no se toca
    assert postproceso.corregir(raw, None) is raw


def test_apagado_con_variable(pg, monkeypatch):
    monkeypatch.setenv("MG_POSTPROCESO", "0")
    assert postproceso.estado(P.slug) is None


# ---------- verificación representativa ----------
def test_oficial_representativo_reduce_a_la_altitud_del_lugar():
    v = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    est = [{"temp_c": 10.0, "alt_m": 1000, "hora": "2026-12-01T12:00:00Z", "viento_kmh": 18},
           {"temp_c": 0.0, "alt_m": 2250, "hora": "2026-12-01T12:00:00Z"},                    # cumbre: no representa el lugar
           {"temp_c": 9.0, "alt_m": 1300, "hora": "2026-12-01T12:00:00Z"}]
    m = verif.oficial_representativo(est, v, 1100)
    # 10 − 0,65 = 9,35 y 9 + 1,3 = 10,3 → mediana 9,825
    assert m["n"] == 2 and m["temp_c"] == pytest.approx(9.82, abs=0.01) and m["crudo_c"] == 9.5 and m["alt"] == 1150
    assert verif.oficial_representativo(est[1:2], v, 1100) is None


def _mock(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_xema_filtra_por_altitud_y_lee_el_archivo():
    pedidos = []

    def h(req: httpx.Request):
        if req.url.path.endswith("yqwd-vj5e.json"):
            return httpx.Response(200, json=[
                {"codi_estacio": "V1", "nom_estacio": "Vielha", "latitud": "42.70", "longitud": "0.80", "altitud": "1029", "nom_estat_ema": "Operativa"},
                {"codi_estacio": "C1", "nom_estacio": "Cim", "latitud": "42.71", "longitud": "0.84", "altitud": "2245", "nom_estat_ema": "Operativa"},
                {"codi_estacio": "D1", "nom_estacio": "Vella", "latitud": "42.70", "longitud": "0.84", "altitud": "1100", "nom_estat_ema": "Desmantellada"}])
        pedidos.append(req.url.params["$where"])
        return httpx.Response(200, json=[{"codi_estacio": "V1", "codi_variable": "32", "data_lectura": d, "valor_lectura": t}
                                         for d, t in [("2026-11-28T11:00:00.000", "8.0"), ("2026-11-28T12:00:00.000", "9.5"), ("2026-11-28T13:00:00.000", "11.0")]])

    sources._cache.clear(); sources._xema_meta = (0, [])
    async with _mock(h) as c:
        r = await sources.xema_near(c, 42.70, 0.847, 25, alt_ref=1121, hacia=datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    assert [o["id"] for o in r] == ["V1"] and r[0]["temp_c"] == 9.5 and r[0]["alt_m"] == 1029     # sin la cumbre ni la desmantelada
    assert "'C1'" not in pedidos[0] and "> '2026-11-28T11:00:00'" in pedidos[0] and "<= '2026-11-28T13:00:00'" in pedidos[0]


async def test_metar_con_altitud_y_archivo():
    vistos = []

    def h(req: httpx.Request):
        vistos.append(dict(req.url.params))
        return httpx.Response(200, json=[
            {"icaoId": "LEVD", "name": "Valladolid", "temp": t, "lat": 41.70, "lon": -4.85, "elev": 846, "reportTime": f"2026-11-28T{hh}:00:00.000Z"}
            for hh, t in [("11", 5), ("12", 7)]] + [{"icaoId": "LEXX", "name": "Alto", "temp": -3, "lat": 41.75, "lon": -4.6, "elev": 1900,
                                                      "reportTime": "2026-11-28T12:00:00.000Z"}])

    sources._cache.clear()
    async with _mock(h) as c:
        r = await sources.metar_near(c, 41.8162, -4.0230, 80, alt_ref=862, hacia=datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    assert [(o["id"], o["temp_c"], o["alt_m"]) for o in r] == [("LEVD", 7, 846)]
    assert vistos[0]["date"] == "20261128_1240" and vistos[0]["hours"] == "2"


# ---------- registro, reverificación y previsión de Guilda ----------
async def test_reverificar_recalcula_o_descarta(pg, monkeypatch):
    _limpia()
    v1 = (datetime.now(UTC) - timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    v2 = v1 - timedelta(hours=6)
    with db.pool().connection() as con:
        for v in (v1, v2):
            con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, obs_c, alt_lugar) VALUES (%s, 'icon_seamless', 24, %s, 12, 7, 1100)",
                        [P.slug, v])

    async def cerca(http, lat, lon, km=40, alt_ref=None, hacia=None):
        assert alt_ref == 1100
        if hacia == v1:
            return [{"temp_c": 11.0, "alt_m": 1100, "hora": hacia.strftime("%Y-%m-%dT%H:%M:%SZ")}]
        return []
    monkeypatch.setattr(sources, "nearby", cerca)
    r = await verif.reverificar(None, pausa_s=0)
    assert r == {"horas": 2, "recalculadas": 1, "descartadas": 1}
    with db.pool().connection() as con:
        f = {x["valida"]: x for x in con.execute("SELECT valida, obs_c, metodo_obs FROM verif_pred").fetchall()}
    assert f[v1]["obs_c"] == 11.0 and f[v1]["metodo_obs"] == 2
    assert f[v2]["obs_c"] is None and f[v2]["metodo_obs"] == 0
    assert (await verif.reverificar(None, pausa_s=0))["horas"] == 0                          # ya hecho: no se repite
    _limpia()


def test_guilda_registra_la_prevision_corregida(pg):
    _limpia()
    ahora = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    with db.pool().connection() as con:                  # icon se pasa siempre 2 °C; gfs acierta
        for d in range(20):
            for h in postproceso.HORAS:
                v = (ahora - timedelta(days=d + 1)).replace(hour=h)
                for m, e in (("icon_seamless", 2.0), ("gfs_seamless", 0.0)):
                    con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, obs_c, metodo_obs) VALUES (%s,%s,24,%s,%s,10,2)",
                                [P.slug, m, v, 10 + e])
    base = datetime(2026, 11, 26, 0, 0)
    raw = {"utc_offset_seconds": 0, "elevation": 1121, "hourly": {"time": [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(48)],
           "temperature_2m_icon_seamless": [12.0] * 48, "temperature_2m_gfs_seamless": [10.0] * 48}}
    verif.registrar(raw, P.slug, datetime(2026, 11, 26, 6, 0, tzinfo=UTC))
    with db.pool().connection() as con:
        f = {(x["modelo"], x["lead_h"]): x for x in con.execute("SELECT modelo, lead_h, pred_c, alt_lugar FROM verif_pred WHERE emitida > now() - interval '1 minute'").fetchall()}
    assert f[("media", 12)]["pred_c"] == 11.0
    assert f[("guilda", 12)]["pred_c"] == pytest.approx(10.0, abs=0.3)                       # icon corregido: los dos dicen ~10
    assert f[("icon_seamless", 12)]["pred_c"] == 12.0 and f[("icon_seamless", 12)]["alt_lugar"] == 1121     # lo crudo se guarda tal cual
    est = postproceso.estado(P.slug)
    assert "guilda" not in est["sesgos"] and "media" not in est["sesgos"]                   # los «modelos» combinados no se corrigen a sí mismos
    res = postproceso.resumen(est)
    icon = next(m for m in res["modelos"] if m["modelo"] == "icon_seamless")
    assert icon["correccion_c"] == pytest.approx(-2.0, abs=0.3) and res["aplicado"] is True
    s = openmeteo.summarize(postproceso.corregir(raw, est), pesos=est["pesos"], now=datetime(2026, 11, 26, 0, 0, tzinfo=UTC))
    assert s["steps"][0]["temperature_2m"]["mean"] == pytest.approx(10.0, abs=0.3)
    _limpia()


async def test_aemet_estaciones_cercanas_de_altitud_parecida(monkeypatch):
    from meteoguilda import aemet_obs
    monkeypatch.setenv("AEMET_API_KEY", "k")
    aemet_obs._inv = (0.0, []); aemet_obs._obs.clear()
    ahora = datetime.now(UTC).replace(microsecond=0)
    fint = lambda dh: (ahora - timedelta(hours=dh)).strftime("%Y-%m-%dT%H:%M:%S+0000")  # noqa: E731

    def h(req: httpx.Request):
        if req.url.host == "opendata.aemet.es" and "/api/" in req.url.path:
            assert req.headers["api_key"] == "k"
            return httpx.Response(200, json={"estado": 200, "datos": "https://opendata.aemet.es/sh/" + req.url.path.rsplit("/", 1)[-1]})
        if req.url.path.endswith("/todasestaciones"):
            return httpx.Response(200, json=[{"indicativo": "4410X", "nombre": "MÉRIDA", "latitud": "385500N", "longitud": "062030W", "altitud": "228"},
                                             {"indicativo": "ALTO", "nombre": "SIERRA", "latitud": "385600N", "longitud": "062500W", "altitud": "900"}])
        return httpx.Response(200, json=[{"idema": "4410X", "fint": fint(1), "ta": 12.0, "alt": 228.0, "vv": 2.0, "prec": 0.0},
                                         {"idema": "4410X", "fint": fint(0), "ta": 13.5, "alt": 228.0, "vv": 3.0, "prec": 0.2}])

    async with _mock(h) as c:
        r = await aemet_obs.cerca(c, 38.92, -6.477, 40, alt_ref=205)
        assert [(o["id"], o["temp_c"], o["viento_kmh"], o["fuente"]) for o in r] == [("4410X", 13.5, 11, "AEMET")]   # sin la de sierra
        r = await aemet_obs.cerca(c, 38.92, -6.477, 40, alt_ref=205, hacia=ahora - timedelta(hours=1))
        assert r[0]["temp_c"] == 12.0
        assert await aemet_obs.cerca(c, 38.92, -6.477, 40, alt_ref=205, hacia=ahora - timedelta(days=2)) == []        # fuera de lo que guarda AEMET
    monkeypatch.delenv("AEMET_API_KEY")
    assert await aemet_obs.cerca(None, 38.92, -6.477) == []


def test_autocomprobacion_pausa_la_correccion(pg):
    _limpia()
    ahora = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    with db.pool().connection() as con:
        for d in range(6):
            for h in postproceso.HORAS:
                v = (ahora - timedelta(days=d + 1)).replace(hour=h)
                for m, pred in (("icon_seamless", 12.0), ("gfs_seamless", 10.0), ("guilda", 13.0), ("media", 10.5)):
                    con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, obs_c, metodo_obs) VALUES (%s,%s,24,%s,%s,10,2)",
                                [P.slug, m, v, pred])
    assert postproceso.estado(P.slug) is None                                                # Guilda (3 °C) peor que la media (0,5 °C): en pausa
    p = postproceso.resumen_pausa(P.slug)
    assert p["pausado"] is True and p["control"]["n"] == 24 and "en pausa" in p["metodo"]
    with db.pool().connection() as con:
        con.execute("UPDATE verif_pred SET pred_c = 10.2 WHERE modelo = 'guilda'")
    postproceso._cache.clear()
    est = postproceso.estado(P.slug)
    assert est is not None and est["control"]["pausado"] is False and postproceso.resumen_pausa(P.slug) is None
    _limpia()


def test_control_variables_convierte_decimal():
    from decimal import Decimal
    from meteoguilda import postproceso
    f = postproceso._floats({"nv": 30, "gv": Decimal("1.2"), "mv": Decimal("1.5"), "nl": 30, "gl": Decimal("0.8"), "ml": None})
    assert f["gv"] + 0.3 == 1.5 and isinstance(f["gl"], float) and f["ml"] is None and f["nv"] == 30
    assert postproceso._floats(None) is None
