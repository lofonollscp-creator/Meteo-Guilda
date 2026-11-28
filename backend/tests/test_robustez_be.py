"""Robustez del backend: peso y freno propio de la cuota de Open-Meteo, pool de PostgreSQL, ingestor APRS y validación de datos.
Sin red: Open-Meteo, AEMET y APRS-IS se simulan."""
import asyncio
import time

import httpx
import psycopg
import pytest

from meteoguilda import aprs_vivo, avisos, db, ingest, qc, store
from meteoguilda.aprs import WeatherObs, parse_packet
from meteoguilda.cuota import Cuota, CuotaAgotada, peso
from meteoguilda.openmeteo import CORE_MODELS, MODELS, URL, _params

from tests.test_api import api  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def _url(params: dict) -> str:
    return str(httpx.Request("GET", URL, params=params).url)


# ---------- cuota de Open-Meteo ----------
def test_peso_como_lo_cuenta_open_meteo():
    assert peso(_url(_params(42.7, 0.85, 5))) == pytest.approx(len(MODELS) * 1.1)            # 13 modelos × 11 variables/10
    pts = "41.0,41.1,41.2"
    assert peso(_url(_params(pts, "2.0,2.1,2.2", 3, CORE_MODELS))) == pytest.approx(3 * len(CORE_MODELS) * 1.1)
    assert peso(_url({"latitude": 1, "longitude": 2, "hourly": "a,b", "forecast_days": 16})) == pytest.approx(16 / 14, abs=0.01)
    assert peso("https://geocoding-api.open-meteo.com/v1/search?name=Tremp") == 1
    assert peso("https://api.open-meteo.com/v1/elevation?latitude=" + ",".join(["1"] * 150)) == 1.5


def test_el_freno_propio_no_deja_acercarse_al_limite_por_minuto():
    c = Cuota()
    u = _url(_params(42.7, 0.85, 5))                       # ≈ 14,3 consultas cada una
    n = 0
    with pytest.raises(CuotaAgotada):
        for _ in range(100):
            c.antes(u, 1000.0)
            n += 1
    assert n * peso(u) <= 600 * c.margen < (n + 1) * peso(u)        # se para justo antes del 80 % de 600
    e = c.estado(1000.0)
    assert e["evitadas_por_margen"] == 1 and e["consultas_estimadas"]["minuto"] <= 480
    assert e["porcentaje"]["minuto"] <= 80 and e["peticiones"]["minuto"] == n
    c.antes(u, 1061.0)                                      # pasado el minuto vuelve a consultar


def test_el_freno_propio_del_dia_y_las_ligeras_siguen():
    c = Cuota()
    c.margen = 0.8
    pesada = _url(_params(",".join(["41.0"] * 50), ",".join(["2.0"] * 50), 3, CORE_MODELS))   # ruta: 50 puntos × 4 modelos ≈ 220
    t = 0.0
    with pytest.raises(CuotaAgotada):
        for _ in range(200):
            c.antes(pesada, t)
            t += 61                                         # repartidas: nunca por minuto ni por hora... hasta el tope del día u hora
    assert c.estado(t)["consultas_estimadas"]["hora"] <= 4000 and c.estado(t)["consultas_estimadas"]["dia"] <= 8000


# ---------- avisos AEMET: espera creciente ----------
def test_aemet_espera_cada_vez_mas_si_sigue_fallando(monkeypatch):
    monkeypatch.setenv("AEMET_API_KEY", "x")

    async def mal(client, key):
        raise httpx.ConnectError("caída")

    monkeypatch.setattr(avisos, "_bajar", mal)
    monkeypatch.setattr(avisos, "_cache", (0, []))
    monkeypatch.setattr(avisos, "_fallos", 0)
    esperas = []
    for _ in range(4):
        monkeypatch.setattr(avisos, "_hasta", 0.0)
        monkeypatch.setattr(avisos, "_lock", None)
        asyncio.run(avisos.todos(None))
        esperas.append(round(avisos._hasta - time.time(), -1))
    assert esperas == [300, 600, 1200, 2400]


# ---------- validación de datos APRS ----------
def test_rechaza_valores_imposibles():
    ok = WeatherObs("EA3XX-13", 42.0, 1.0, wind_dir=180, temp_c=10, rain_1h_mm=5, rain_24h_mm=40)
    assert qc.range_ok(ok)
    for malo in (dict(wind_dir=400), dict(rain_1h_mm=999), dict(rain_24h_mm=5000), dict(lat=95.0), dict(lon=200.0)):
        assert not qc.range_ok(WeatherObs(**{**ok.__dict__, **malo})), malo
    # posición con latitud 99° (99 59.99 N): ni se guarda ni tumba el lote
    assert aprs_vivo.parse_posicion("EA3XX-9>APRS:!9959.99N/00100.00E>") is None
    p = aprs_vivo.parse_posicion("EA3XX-9>APRS:!4200.00N/00100.00E>/A=999999 hola")
    assert p and p["altitud_m"] is None and p["lat"] == 42.0


# ---------- base de datos ----------
def test_pool_con_nombre_y_statement_timeout(pg):
    with db.pool().connection() as con:
        r = con.execute("SELECT current_setting('application_name') AS app, current_setting('statement_timeout') AS st").fetchone()
    assert r["app"].startswith("meteoguilda-") and r["st"] == "15s"
    with pytest.raises(psycopg.errors.QueryCanceled):
        with db.pool().connection() as con:
            con.execute("SET statement_timeout = 200")
            try:
                con.execute("SELECT pg_sleep(2)")
            finally:
                con.execute("RESET statement_timeout")
    e = db.estado_pool()
    assert e["abierto"] and e["maximo"] == 8 and e["statement_timeout_ms"] == 15000


def test_obs_conserva_la_hora_de_recepcion_y_la_purga_va_por_lotes(clean):
    o = parse_packet("EA3XX-13>APRS:@092345z4200.00N/00100.00E_220/004g005t050h50b10132")
    viejo = parse_packet("EA3YY-13>APRS:@092345z4200.00N/00100.00E_220/004g005t050h50b10132")
    o.recibido = time.time() - 120
    viejo.recibido = time.time() - 8 * 86400
    store.insert_many([o, viejo])
    with db.pool().connection() as con:
        edades = {r["callsign"]: r["s"] for r in con.execute("SELECT callsign, extract(epoch FROM now() - ts) AS s FROM obs").fetchall()}
    assert 100 < edades["EA3XX-13"] < 200
    assert store.purge(lote=1) == 1 and [x.callsign for _, x in store.nearby(42.0, 1.0, 5)] == ["EA3XX-13"]


def test_volcado_aguanta_un_corte_de_la_base(monkeypatch):
    vol = ingest.Volcado()
    llamadas = []

    def cae(items):
        llamadas.append(len(list(items)))
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    monkeypatch.setattr(ingest.store, "insert_many", cae)
    monkeypatch.setattr(ingest.aprs_vivo, "guardar", lambda pos: len(pos))
    for i in range(60):
        vol.añadir(wx=WeatherObs(f"EA3X{i}", 42.0, 1.0, temp_c=10))
    assert vol.toca(1000.0) and vol.volcar(1000.0) is False
    assert len(vol.wx) == 60 and vol.reintento_en == 1002.0 and not vol.toca(1001.0)     # espera antes de reintentar
    assert vol.volcar(1002.0) is False and vol.reintento_en == 1006.0                    # la espera crece
    guardadas = []
    monkeypatch.setattr(ingest.store, "insert_many", lambda items: guardadas.extend(items))
    assert vol.volcar(1006.0) and len(guardadas) == 60 and not vol.wx and vol.caida_desde is None
    assert all(abs(o.recibido - time.time()) < 60 for o in guardadas)


def test_volcado_tiene_tope_de_memoria():
    vol = ingest.Volcado()
    for i in range(ingest.MAX_PENDIENTES + 10):
        vol.añadir(wx=WeatherObs(f"C{i}", 42.0, 1.0, temp_c=1), pos={"callsign": f"C{i}"})
    assert len(vol.wx) == ingest.MAX_PENDIENTES and len(vol.pos) == ingest.MAX_PENDIENTES and vol.wx[0].callsign == "C10"


# ---------- ingestor: sin bucles calientes ----------
class _SockCierra:
    """APRS-IS que acepta y cierra enseguida (sin error): antes provocaba reconexiones sin pausa."""
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def settimeout(self, t):
        pass

    def makefile(self, *a, **k):
        import io

        class F(io.StringIO):
            def write(self, s):
                return len(s)
        return F("# aprsc 2.1\n")


def test_reconexion_con_espera_creciente_aunque_el_servidor_cierre_sin_error(monkeypatch):
    esperas = []

    class Basta(Exception):
        pass

    def dormir(s):
        esperas.append(s)
        if len(esperas) >= 6:
            raise Basta

    monkeypatch.setattr(ingest.db, "init_schema_con_reintentos", lambda *a, **k: True)
    monkeypatch.setattr(ingest.socket, "create_connection", lambda *a, **k: _SockCierra())
    monkeypatch.setattr(ingest.time, "sleep", dormir)
    with pytest.raises(Basta):
        ingest.run()
    assert esperas[0] == 5 and all(b > a for a, b in zip(esperas, esperas[1:])) and esperas[-1] <= 330


def test_reconexion_tras_error_de_red(monkeypatch):
    esperas = []

    def falla(*a, **k):
        raise ConnectionRefusedError("rechazada")

    def dormir(s):
        esperas.append(s)
        if len(esperas) >= 12:
            raise KeyboardInterrupt

    monkeypatch.setattr(ingest.db, "init_schema_con_reintentos", lambda *a, **k: True)
    monkeypatch.setattr(ingest.socket, "create_connection", falla)
    monkeypatch.setattr(ingest.time, "sleep", dormir)
    with pytest.raises(KeyboardInterrupt):
        ingest.run()
    assert esperas[0] == 5 and max(esperas) <= 330 and esperas[-1] > 250        # tope de ~5 min


# ---------- API: salud y panel ----------
def test_health_da_503_sin_base(api, monkeypatch):  # noqa: F811
    assert api.get("/api/health").json() == {"ok": True, "db": True}
    monkeypatch.setattr(db, "available", lambda *a, **k: False)
    r = api.get("/api/health")
    assert r.status_code == 503 and r.json() == {"ok": False, "db": False}


def test_admin_estado_muestra_pool_ingesta_y_open_meteo(cli, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MG_ADMIN_TOKEN", "t0k")
    d = cli.get("/api/admin/estado", headers={"x-admin-token": "t0k"}).json()
    assert d["base_datos"]["responde"] is True and d["base_datos"]["pool"]["abierto"]
    assert {"consultas_estimadas_24h", "porcentaje", "frenado", "evitadas_por_margen"} <= set(d["open_meteo"])
    assert {"ultimo_paquete_hace_s", "paquetes_24h", "ultima_posicion_hace_s"} <= set(d["aprs"])


def test_varios_lugares_seguidos_no_dan_429(api):  # noqa: F811
    """Una persona que abre 10 lugares (≈12 llamadas «point» cada uno) no se queda sin servicio."""
    for i in range(120):
        r = api.get(f"/api/activity?activity=senderismo&lat=42.70&lon=0.8{i % 10}")
        assert r.status_code != 429, i


def test_volcado_descarta_un_lote_que_la_base_rechaza_sin_atascarse(monkeypatch):
    vol = ingest.Volcado()

    def rechaza(items):
        raise psycopg.errors.InvalidParameterValue("Latitude values must be between -90 and 90")

    monkeypatch.setattr(ingest.store, "insert_many", rechaza)
    vol.añadir(wx=WeatherObs("EA3X", 42.0, 1.0, temp_c=1))
    assert vol.volcar(1000.0) and not vol.wx and vol.reintento_en == 0.0


def test_admin_estado_sin_base_responde_rapido_y_avisa(cli, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MG_ADMIN_TOKEN", "t0k")
    monkeypatch.setattr(db, "available", lambda *a, **k: False)
    t = time.time()
    d = cli.get("/api/admin/estado", headers={"x-admin-token": "t0k"}).json()
    assert time.time() - t < 3 and d["base_datos"]["responde"] is False
    assert d["semaforo"] == "rojo" and any(a["id"] == "base" for a in d["alertas"])


# ---------- contador de Open-Meteo persistente ----------
def test_contador_de_open_meteo_sobrevive_a_un_reinicio(pg, monkeypatch):
    from meteoguilda import cuota as cm
    u = _url(_params(42.7, 0.85, 5))
    viejo = Cuota()
    now = time.time()
    for i in range(10):
        viejo.antes(u, now - 600 + i)
    viejo.antes(u, now - 90000)                         # de hace más de 24 h: no se guarda
    viejo.limite_alcanzado("Hourly API request limit exceeded", now - 10)
    monkeypatch.setattr(cm, "cuota", viejo)
    assert cm.guardar()
    nuevo = Cuota()                                    # «reinicio»
    nuevo.antes(u, now)
    monkeypatch.setattr(cm, "cuota", nuevo)
    assert cm.cargar()
    e = nuevo.estado(now + 1)
    assert e["peticiones"]["dia"] == 11 and e["consultas_estimadas"]["dia"] == pytest.approx(11 * peso(u), abs=0.1)
    assert e["frenado"] and e["motivo"] == "por hora" and e["rechazadas_429"] == 1
    with db.pool().connection() as con:
        assert len(con.execute("SELECT v FROM kv_cache WHERE k=%s", [cm.CLAVE_KV]).fetchone()["v"]) < 2000      # agrupado por minuto


def test_cargar_sin_base_ni_datos_no_rompe(monkeypatch):
    from meteoguilda import cuota as cm
    c = Cuota()
    c.importar({"v": 99, "eventos": [[1, "x", 1, 1]]})
    c.importar("basura")
    assert not c.eventos
