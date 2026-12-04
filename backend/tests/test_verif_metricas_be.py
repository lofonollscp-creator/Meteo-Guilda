"""Verificación ampliada (temperatura, viento y lluvia frente a estaciones oficiales y balizas APRS; métricas 24 h / 7 d / 30 d)
y cierre de sesión a prueba de otros sitios. Sin red: las estaciones oficiales se simulan y las balizas APRS se insertan en la base."""
from datetime import datetime, timedelta, timezone

import pytest

from meteoguilda import db, sources, verif
from meteoguilda.places import PLACES

from tests.test_api import api  # noqa: F401
from tests.test_seguridad_be import PROXY, _cli, seg  # noqa: F401
from tests.test_verif import _raw

P = PLACES[0]
UTC = timezone.utc


def _limpia():
    with db.pool().connection() as con:
        con.execute("DELETE FROM verif_pred")
        con.execute("TRUNCATE obs RESTART IDENTITY")


def _raw_completo():
    r = _raw()
    h = r["hourly"]
    h["wind_speed_10m_icon_seamless"] = [3.0] * 72
    h["wind_speed_10m_gfs_seamless"] = [6.0] * 72
    h["precipitation_icon_seamless"] = [0.0] * 72
    h["precipitation_gfs_seamless"] = [1.0] * 72
    return r


def _baliza(call, dlat, ts, temp_f, viento_mph, lluvia_cent):
    """Inserta una observación APRS a unos km del lugar, a la hora `ts`."""
    with db.pool().connection() as con:
        con.execute("INSERT INTO obs (callsign, ts, geom, temp_c, wind_ms, rain_1h_mm) VALUES (%s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s, %s, %s)",
                    [call, ts, P.lon, P.lat + dlat, round((temp_f - 32) * 5 / 9, 1), round(viento_mph * 0.44704, 1), lluvia_cent * 0.254])


async def test_verificar_guarda_viento_lluvia_y_balizas_aprs(pg, monkeypatch):
    _limpia()
    verif.registrar(_raw_completo(), P.slug, datetime(2026, 11, 26, 6, 10, tzinfo=UTC))
    valida = datetime(2026, 11, 26, 18, 0, tzinfo=UTC)
    hora = "2026-11-26T18:00:00Z"

    async def cerca(http, lat, lon, km=40, **kw):
        return [{"temp_c": 11.0, "viento_kmh": 18, "lluvia_1h_mm": 0.0, "hora": hora, "fuente": "XEMA"},
                {"temp_c": 13.0, "viento_kmh": 36, "hora": hora, "fuente": "METAR"}]
    monkeypatch.setattr(sources, "nearby", cerca)
    _baliza("EA3AA-13", 0.05, valida - timedelta(minutes=10), 50, 4, 0)      # 10 °C
    _baliza("EA3AA-13", 0.05, valida - timedelta(hours=2), 90, 4, 0)        # lectura lejana en el tiempo: se ignora
    _baliza("EA3BB-13", -0.05, valida + timedelta(minutes=5), 54, 8, 10)    # 12,2 °C
    _baliza("EA3CC-13", 1.5, valida, 20, 0, 0)                              # a > 25 km: fuera
    hechas = await verif.verificar(None, datetime(2026, 11, 26, 18, 30, tzinfo=UTC))
    assert hechas == 8                                                      # (2 modelos + «guilda» y «media») a 12 h × (oficial + APRS)
    with db.pool().connection() as con:
        r = con.execute("SELECT * FROM verif_pred WHERE modelo = 'gfs_seamless' AND lead_h = 12").fetchone()
    assert r["pred_viento"] == 6.0 and r["pred_lluvia"] == 1.0
    assert r["obs_c"] == 12.0 and r["obs_viento"] == pytest.approx(7.5) and r["obs_lluvia"] == 0.0
    assert r["n_aprs"] == 2 and r["obs_aprs_c"] == pytest.approx(11.1, abs=0.05) and r["obs_aprs_lluvia"] == pytest.approx(1.27, abs=0.01)
    assert await verif.verificar(None, datetime(2026, 11, 26, 18, 30, tzinfo=UTC)) == 0     # no se repite


def _sembrar(dias_atras: float, modelo: str, pred: tuple, obs: tuple, aprs: tuple | None = None, lugar: str = P.slug):
    valida = datetime.now(UTC) - timedelta(days=dias_atras)
    with db.pool().connection() as con:
        con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, pred_viento, pred_lluvia, obs_c, obs_viento, obs_lluvia, "
                     "obs_aprs_c, obs_aprs_viento, obs_aprs_lluvia, verificada_aprs) VALUES (%s,%s,24,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     [lugar, modelo, valida, *pred, *obs, *(aprs or (None, None, None)), valida if aprs else None])


def test_metricas_por_modelo_variable_fuente_y_ventana(pg):
    _limpia()
    for i in range(4):                                    # últimas 24 h: ICON acierta, GFS +2 °C y llueve cuando no
        _sembrar(0.1 + i * 0.1, "icon_seamless", (10, 3, 0), (10, 3, 0), (9, 1, 0))
        _sembrar(0.1 + i * 0.1, "gfs_seamless", (12, 5, 1.0), (10, 3, 0), (9, 1, 0))
    for i in range(4):                                    # hace 3 días: ICON falla 4 °C (solo cuenta en 7 d y 30 d)
        _sembrar(3 + i * 0.1, "icon_seamless", (14, 3, 0), (10, 3, 0))
    _sembrar(40, "icon_seamless", (30, 3, 0), (10, 3, 0))                 # hace 40 días: fuera de todo
    _sembrar(0.1, "icon_seamless", (50, 3, 0), (10, 3, 0), lugar="x:41.00,2.00")    # otro lugar: no se mezcla
    m = verif._metricas([P.slug], 24, min_n=3)
    t24 = m["ventanas"]["24h"]["temperatura"]["oficial"]
    assert [x["modelo"] for x in t24] == ["icon_seamless", "gfs_seamless"] and t24[0]["mae"] == 0 and t24[1]["sesgo"] == 2
    t7 = {x["modelo"]: x for x in m["ventanas"]["7d"]["temperatura"]["oficial"]}
    assert t7["icon_seamless"]["n"] == 8 and t7["icon_seamless"]["mae"] == 2 and t7["icon_seamless"]["sesgo"] == 2
    assert m["ventanas"]["30d"]["temperatura"]["oficial"][0]["n"] in (4, 8)
    ll = {x["modelo"]: x for x in m["ventanas"]["24h"]["lluvia"]["oficial"]}
    assert ll["icon_seamless"]["acierto_lluvia_pct"] == 100 and ll["gfs_seamless"]["acierto_lluvia_pct"] == 0
    va = {x["modelo"]: x for x in m["ventanas"]["24h"]["viento"]["aprs"]}
    assert va["icon_seamless"]["sesgo"] == 2 and va["gfs_seamless"]["mae"] == 4               # balizas APRS más resguardadas
    assert m["mejor"]["24h"]["temperatura"]["oficial"] == "DWD ICON" and m["unidades"]["viento"] == "m/s"
    assert m["ventanas"]["7d"]["temperatura"]["aprs"][0]["n"] == 4                            # en APRS solo hay las de 24 h


def test_metricas_usa_indice(pg):
    _limpia()
    sql, _ = verif._sql_metricas()
    with db.pool().connection() as con:
        con.execute("SET enable_seqscan = off")
        plan = "\n".join(r["QUERY PLAN"] for r in con.execute("EXPLAIN " + sql, [24, [P.slug]]).fetchall())
        con.execute("RESET enable_seqscan")
    assert "verif_pred_lugar" in plan or "verif_pred_valida" in plan or "verif_pred_pkey" in plan


def test_endpoint_metricas_y_lugares_ajenos(seg):  # noqa: F811
    _limpia()
    verif._cache_metricas.clear()
    for i in range(3):
        _sembrar(0.2 + i * 0.1, "icon_seamless", (11, 3, 0), (10, 3, 0))
    c = _cli(seg["a"])
    d = c.get("/api/verificacion/metricas", headers=PROXY).json()
    assert d["ventanas"]["24h"]["temperatura"]["oficial"][0]["mae"] == 1 and set(d["ventanas"]) == {"24h", "7d", "30d"}
    assert c.get(f"/api/verificacion/metricas?lugar={P.slug}&lead=12", headers=PROXY).status_code == 200
    assert c.get("/api/verificacion/metricas?lead=6", headers=PROXY).status_code == 422
    # el lugar extra de otra persona (podría ser su casa) no se puede consultar
    assert c.get("/api/verificacion/metricas?lugar=x:41.00,2.00", headers=PROXY).status_code == 404


# ---------- cierre de sesión ----------
def _sesion_viva(token) -> bool:
    from meteoguilda import oauth
    with db.pool().connection() as con:
        return con.execute("SELECT count(*) AS n FROM web_sessions WHERE token_hash = %s", [oauth.sha256(token)]).fetchone()["n"] == 1


@pytest.mark.parametrize("cab", [{"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"},
                                 {"referer": "https://otra.example.test/pagina"}])
def test_logout_desde_otro_sitio_pide_confirmar(seg, cab):  # noqa: F811
    c = _cli(seg["a"])
    r = c.get("/api/auth/logout", headers=cab)
    assert r.status_code == 200 and 'method="post"' in r.text and _sesion_viva(seg["a"])
    assert c.post("/api/auth/logout", headers={**cab, "origin": "https://otra.example.test"}).status_code == 403
    assert _sesion_viva(seg["a"])


@pytest.mark.parametrize("cab", [{"sec-fetch-site": "same-origin"}, {"sec-fetch-site": "none"},
                                 {"referer": "https://radio.example.test/#ajustes"}, {}])
def test_logout_desde_el_propio_sitio_funciona(seg, cab):  # noqa: F811
    c = _cli(seg["a"])
    r = c.get("/api/auth/logout", headers=cab)
    assert r.status_code == 200 and "Sesión cerrada" in r.text and not _sesion_viva(seg["a"])


def test_logout_confirmado_por_post_del_propio_sitio(seg):  # noqa: F811
    c = _cli(seg["a"])
    assert c.post("/api/auth/logout", headers={"sec-fetch-site": "same-origin"}).status_code == 200
    assert not _sesion_viva(seg["a"])
