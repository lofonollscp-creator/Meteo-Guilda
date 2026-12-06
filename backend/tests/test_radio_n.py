"""Paquete N-radio (dic-2026): cobertura honesta (llega / probable / improbable / no_llega mientras no está calculada) y carril
rápido de coberturas."""
import asyncio

import pytest

from meteoguilda import radiodifusion as rd
from tests.test_api import api  # noqa: F401
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401
from tests.test_radio_fuentes import SITIOS, mini  # noqa: F401
from tests.test_v04 import cli  # noqa: F401


def test_estado(mini):  # noqa: F811
    col, vic, fr = SITIOS
    assert rd.estado(col, 41.39, 2.17) == "llega" and rd.estado(col, 41.95, 2.31) == "no_llega"
    assert rd.estado(vic, 41.95, 2.31) == "probable" and rd.estado(vic, 41.39, 2.17) == "improbable"
    # diagrama de Francia: hacia el este (10 kW) llega más lejos que hacia el oeste (0,1 kW)
    assert rd.estado(fr, 42.7, 3.15) == "probable" and rd.estado(fr, 42.7, 2.65) == "improbable"
    assert rd.estimada({**vic, "ubic": "municipio"}, 41.9, 2.31)


def test_buscar_y_punto_probables(mini):  # noqa: F811
    r = rd.buscar("Catalunya Ràdio", 41.95, 2.31)["radios"][0]
    assert not r["llega_aqui"] and r["probable_aqui"] and r["fm"][0]["mhz"] == 101.4 and r["fm"][0]["estado"] == "probable"
    assert r["fm"][1]["estado"] == "no_llega"
    p = rd.punto(41.92, 2.29)
    assert p["frecuencias"] == [] and [x["mhz"] for x in p["probables"]] == [101.4] and p["probables"][0]["estado"] == "probable"
    aqui = rd.punto(41.39, 2.17)
    assert all(x["estado"] == "llega" for x in aqui["frecuencias"]) and aqui["probables"] == []
    m = rd.memorias_fm(41.92, 2.29)
    assert [(f["mhz"], f["estado"], f["llega"]) for f in m["frecuencias"]] == [(101.4, "probable", False)]
    b = rd.dab(42.7, 3.0)
    assert b["pais"] == "FR" and b["bloques"][0]["estado"] == "probable" and b["bloques"][0]["llega"] is False


def test_api_estado(cli, mini):  # noqa: F811
    j = cli.get("/api/radiodifusion/buscar", params={"q": "catalunya", "lat": 41.95, "lon": 2.31}).json()
    assert j["radios"][0]["probable_aqui"] and "probable" in j["nota"]
    r = cli.post("/api/radiodifusion/ruta", json={"coords": [[41.3, 2.0], [41.95, 2.3]], "radio": "Catalunya Ràdio", "compacto": True}).json()
    assert r["estimado_pct"] > 0 and r["puntos"][-1][2] == 101.4


def test_ruta_con_rds(mini):  # noqa: F811
    r = rd.compactar(rd.sintonizar([(42.7, 2.95), (42.72, 3.0)], "France Inter", 2))
    assert r["rds"] == {"87.6": "INTER"} and r["cambios"][0]["rds"] == "INTER"


async def test_cola_rapida(monkeypatch):
    monkeypatch.setattr(rd, "_cob", {})
    rd._cola.clear()
    hechos = []

    async def calc(http, sid):
        hechos.append(sid)
        rd.coberturas()[sid] = {"anillo": [], "radio_km": 1}
        return {"id": sid}
    monkeypatch.setattr(rd, "calcular", calc)
    monkeypatch.setattr(rd, "PAUSA_S", 0)
    rd.encolar(["a", "b", "c"])
    t = asyncio.create_task(rd.cola_loop(None, cada_s=0.01, por_vuelta=2))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(hechos) == 3:
            break
    t.cancel()
    assert sorted(hechos) == ["a", "b", "c"] and not rd._cola
    with pytest.raises(asyncio.CancelledError):
        await t


# ---------- N2: nombres de emisoras de la comunidad ----------
def _local_sin_nombre():
    from meteoguilda import radiodifusion as rd_
    for s in rd_.datos()["sitios"]:
        if s["pais"] == "ES" and s.get("ubic") == "exacta":
            e = next((e for e in s.get("emisoras", []) if e.get("red") == "local" and not e.get("nombre")), None)
            if e:
                return s, e
    raise AssertionError("sin FM local sin nombre")


@pytest.fixture
def local_sin_nombre(monkeypatch):
    from meteoguilda import db
    for f in (rd._por_id, rd._indice, rd._nombres):
        f.cache_clear()
    s, e = _local_sin_nombre()
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_nombres WHERE sub = 'qa'")
        con.execute("DELETE FROM push_subs WHERE endpoint = 'https://web.push.apple.com/qa-nombre'")
        con.execute("INSERT INTO push_subs (endpoint, sub, p256dh, auth) VALUES ('https://web.push.apple.com/qa-nombre', 'qa', 'p', 'a')")
    yield s, e
    e.pop("nombre", None)
    e.pop("fuente_nombre", None)
    rd._indice.cache_clear()
    rd._nombres.cache_clear()
    with db.pool().connection() as con:
        con.execute("DELETE FROM radio_nombres WHERE sub = 'qa'")
        con.execute("DELETE FROM push_subs WHERE endpoint = 'https://web.push.apple.com/qa-nombre'")


def test_nombres_comunidad(cli, monkeypatch, local_sin_nombre):  # noqa: F811
    from meteoguilda import db, radio_nombres as rn
    s, e = local_sin_nombre
    monkeypatch.setenv("MG_ADMIN_SUBS", "otra")
    assert cli.post("/api/radiodifusion/nombres", json={"mhz": e["mhz"], "nombre": "Radio QA"}).status_code == 422
    assert cli.post("/api/radiodifusion/nombres", json={"sitio": "nada", "mhz": 99.0, "nombre": "Radio QA"}).status_code == 404
    otra = round(e["mhz"] + 0.3, 1) if e["mhz"] < 107 else 87.6
    if not any(abs(x["mhz"] - otra) < 0.06 for x in s["emisoras"]):
        assert cli.post("/api/radiodifusion/nombres", json={"sitio": s["id"], "mhz": otra, "nombre": "Radio QA"}).status_code == 422
    con_nombre = next((x for x in rd.datos()["sitios"] if x["pais"] == "FR" and x.get("emisoras")), None)
    assert cli.post("/api/radiodifusion/nombres", json={"sitio": con_nombre["id"], "mhz": con_nombre["emisoras"][0]["mhz"],
                                                       "nombre": "Otra"}).status_code == 409
    r = cli.post("/api/radiodifusion/nombres", json={"lat": s["lat"] + 0.01, "lon": s["lon"], "mhz": e["mhz"], "nombre": "  Ràdio   QA  "})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["sitio"] == s["id"] and j["nombre"] == "Ràdio QA" and j["estado"] == "pendiente"
    m = cli.get("/api/radiodifusion/nombres/mias").json()
    assert m["revisor"] is False and m["propuestas"][0]["centro"] == s.get("nombre")
    assert cli.get("/api/radiodifusion/nombres/revision").status_code == 403
    monkeypatch.setenv("MG_ADMIN_SUBS", "qa")
    pend = cli.get("/api/radiodifusion/nombres/revision").json()["propuestas"]
    assert any(p["id"] == j["id"] and p["actual"] == "FM local" for p in pend)
    assert rd.buscar("Ràdio QA", s["lat"], s["lon"])["radios"] == []
    ok = cli.post(f"/api/radiodifusion/nombres/revision/{j['id']}", json={"aprobar": True, "nota": "Comprobado"}).json()
    assert ok["estado"] == "aprobada"
    assert cli.post(f"/api/radiodifusion/nombres/revision/{j['id']}", json={"aprobar": True}).status_code == 409
    b = rd.buscar("radio qa", s["lat"], s["lon"])["radios"]
    assert b and b[0]["radio"] == "Ràdio QA" and b[0]["fm"][0]["mhz"] == e["mhz"] and e["fuente_nombre"] == "Comunidad"
    # al reiniciar se vuelven a poner los aprobados
    e.pop("nombre"); e.pop("fuente_nombre")
    assert rn.aplicar(forzar=True) >= 1 and e["nombre"] == "Ràdio QA"
    with db.pool().connection() as con:
        cola = con.execute("SELECT titulo, cuerpo FROM push_cola WHERE endpoint = 'https://web.push.apple.com/qa-nombre'").fetchall()
    assert any(c["titulo"] == "Nombre de emisora por revisar" for c in cola) is False   # revisores eran «otra» al proponer
    assert any(c["titulo"] == "Nombre de emisora aprobado" and "Comprobado" in c["cuerpo"] for c in cola)
    assert rn.borrar_de("qa") == 1


async def test_nombres_mcp_y_asistente(api_simulada, monkeypatch):  # noqa: F811
    from meteoguilda import assistant_tools as at, mcp_server
    from tests.test_mcp_herramientas_be import _ctx
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"propose_radio_station_name", "my_radio_name_proposals", "review_radio_name_proposals", "resolve_radio_name_proposal"} <= nombres
    await mcp_server.propose_radio_station_name(ctx=_ctx("sub-ana"), mhz=87.7, name="RAC1", lat=41.55, lon=2.11)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/nombres"
    await mcp_server.resolve_radio_name_proposal(ctx=_ctx("sub-ana"), proposal_id=4, approve=True)
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/nombres/revision/4"
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((method, path, cuenta, kw.get("json") or kw.get("params")))
        return {"id": 4, "estado": "pendiente"}

    async def res(env, q):
        return {"name": "Sabadell", "lat": 41.55, "lon": 2.11}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub="qa")
    r = await at.ejecutar(env, "nombrar_emisora", {"frecuencia": "87,7", "nombre": "RAC1", "lugar": "Sabadell"})
    assert r["ok"] and llamadas[-1][1] == "/api/radiodifusion/nombres" and llamadas[-1][3]["mhz"] == 87.7 and llamadas[-1][2] is True
    assert llamadas[-1][3]["lat"] == 41.55
    r = await at.ejecutar(env, "revisar_propuestas", {"id": "n4", "aprobar": "sí"})
    assert r["ok"] and llamadas[-1][1] == "/api/radiodifusion/nombres/revision/4" and llamadas[-1][3]["aprobar"] is True
    assert not (await at.ejecutar(at.Entorno(app=None, http=None, sub=None), "nombrar_emisora", {"frecuencia": "87.7", "nombre": "RAC1"}))["ok"]
    assert "nombrar_emisora" in at.catalogo_texto()


# ---------- N4: datos de radio al día ----------
import base64 as _b64  # noqa: E402
import copy  # noqa: E402

import httpx  # noqa: E402

from meteoguilda import radio_actualizacion as ra  # noqa: E402


def _fila_html(ruta, tipo, frec, radio, sitio):
    enc = _b64.b64encode(ruta.encode()).decode()
    return (f'<tr><td>{tipo}</td><td>{frec}</td><td>{radio}</td><td>{sitio}</td>'
            f'<td><button data-action-url="{enc}">Voir</button></td></tr>')


def _pagina_radio(nombre, filas):
    return f"<h1>{nombre}</h1><table>" + "".join(_fila_html(*f) for f in filas) + "</table>"


FICHA = ("<h3>Latitude</h3><p>42º N 45' 00</p><h3>Longitude</h3><p>3º E 00' 00</p><h3>Service de radio</h3><p>Radio Test</p>"
         "<h3>Fréquence</h3><p>99.9 MHz</p><h3>PAR max (Puissance apparente rayonnée)</h3><p>4 kW</p>"
         "<h3>Hauteur d'antenne</h3><p>30 m</p><h3>Nom de l'émetteur</h3><p>66 - PERPIGNAN - PIC NEULOS</p><h3>Département</h3><p>66</p>")


def test_lectura_arcom():
    h = _pagina_radio("Radio Test", [("/r/emetteur/a", "FM", "99.9MHz", "Radio Test (locale)", "66 - PERPIGNAN"),
                                     ("/r/otra-cosa", "FM", "1", "x", "y")])
    f = ra.filas_de_radio(h)
    assert f == {"/r/emetteur/a": ["FM", "99.9MHz", "Radio Test (locale)", "66 - PERPIGNAN", "Radio Test"]}
    e = ra.ficha_emisor("/r/emetteur/a", f["/r/emetteur/a"], FICHA)
    assert e["mhz"] == 99.9 and e["erp_kw"] == 4.0 and e["lat"] == 42.75 and e["lon"] == 3.0 and e["radio"] == "Radio Test"
    assert ra.bonito("66 - PERPIGNAN - PIC NEULOS") == "Perpignan - Pic Neulos" and ra.bonito("66 - FOIX - FOIX") == "Foix"
    b = ra.baja_de("/r/emetteur/d", ["DAB+", "Bloc 11A", "FIP (national)", "66 - PERPIGNAN - PIC NEULOS", "FIP"])
    assert b["dab"] and b["bloque"] == "11A" and b["radio"] == "FIP"
    altas, bajas = ra.comparar({"x": ["FM", "88", "A"], "y": ["FM", "90", "B"]}, {"x": ["FM", "88", "A"], "y": ["FM", "91", "B"], "z": ["FM", "95", "C"]})
    assert altas == ["y", "z"] and bajas == ["y"]


@pytest.fixture
def datos_mini(monkeypatch):
    d = {"version": "t", "fuentes": {}, "sitios": copy.deepcopy(SITIOS)}
    monkeypatch.setattr(rd, "datos", lambda: d)
    for f in (rd._indice, rd._nombres, rd._por_id):
        f.cache_clear()
    yield d
    for f in (rd._indice, rd._nombres, rd._por_id):
        f.cache_clear()


def test_parches(datos_mini):
    fr = datos_mini["sitios"][2]
    e = ra.ficha_emisor("/r/emetteur/a", ["FM", "99.9MHz", "Radio Test", "66 - PERPIGNAN - PIC NEULOS", "Radio Test"], FICHA)
    assert ra.aplicar_alta({**e, "lat": 42.7, "lon": 2.9}) == "fr:42.700,2.900"
    assert [x["mhz"] for x in fr["emisoras"]] == [87.6, 99.9] and fr["erp_az"][0] == 10.0
    ra.aplicar_alta({**e, "lat": 42.7, "lon": 2.9})                      # idempotente
    assert len(fr["emisoras"]) == 2
    nuevo = ra.aplicar_alta({**e, "dab": True, "mhz": None, "bloque": "6A", "radio": "Radio DAB", "mux": "M1"})
    s = rd._por_id()[nuevo]
    assert s["nombre"] == "Perpignan - Pic Neulos" and s["dab"][0]["radios"] == ["Radio DAB"] and s in datos_mini["sitios"]
    assert ra.aplicar_baja({"dab": False, "mhz": 87.6, "radio": "France Inter", "sitio": "66 - PERPIGNAN - PIC NEULOS"}) == 1
    assert ra.aplicar_baja({"dab": True, "bloque": "11A", "radio": "FIP", "sitio": "66 - PERPIGNAN - PIC NEULOS"}) == 1
    assert [x["mhz"] for x in fr["emisoras"]] == [99.9] and fr["dab"][0]["radios"] == ["France Inter"]
    rd._indice.cache_clear(); rd._nombres.cache_clear()
    assert rd.buscar("radio test", 42.7, 2.9)["radios"][0]["fm"][0]["mhz"] == 99.9


async def test_comprobar_arcom(datos_mini, monkeypatch):
    from meteoguilda import db
    base = {"/r/emetteur/viejo": ["FM", "87.6MHz", "France Inter (national)", "66 - PERPIGNAN - PIC NEULOS", "France Inter"],
            "/r/emetteur/igual": ["FM", "101.4MHz", "Catalunya Ràdio", "08 - VIC", "Catalunya Ràdio"]}
    paginas = {ra.ARCOM_LISTA: '<a href="/radio-et-audio-numerique/radio-fm-dab/radios/test">x</a>',
               "/radio-et-audio-numerique/radio-fm-dab/radios/test": _pagina_radio("Radio Test", [
                   ("/r/emetteur/igual", "FM", "101.4MHz", "Catalunya Ràdio", "08 - VIC"),
                   ("/r/emetteur/a", "FM", "99.9MHz", "Radio Test (locale)", "66 - PERPIGNAN - PIC NEULOS")]),
               "/r/emetteur/a": FICHA}

    def responder(req):
        return httpx.Response(200, text=paginas.get(req.url.path, "")) if req.url.path in paginas else httpx.Response(404)
    with db.pool().connection() as con:
        con.execute("DELETE FROM radiodifusion_fuentes WHERE fuente = 'arcom'")
        con.execute("DELETE FROM radiodifusion_parches")
    monkeypatch.setattr(ra, "_foto", lambda fuente: base if fuente == "arcom" else None)
    async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as http:
        r = await ra.comprobar_arcom(http, pausa=0)
        assert r["ok"] and r["altas"] == 1 and r["bajas"] == 1, r
        fr = rd._por_id()["fr:42.700,2.900"]
        assert [x["mhz"] for x in fr["emisoras"]] == []
        assert any(x["mhz"] == 99.9 for x in rd._por_id()["fr:42.750,3.000"]["emisoras"])
        with db.pool().connection() as con:
            assert con.execute("SELECT count(*) AS n FROM radiodifusion_parches").fetchone()["n"] == 2
        est = ra.estado()
        assert est["parches_francia"] == {"alta": 1, "baja": 1} and est["comprobaciones"][0]["resumen"]["altas"] == 1
        # respuesta a medias: no se aplica nada
        monkeypatch.setattr(ra, "_foto", lambda fuente: {f"/r/{i}": ["FM", "1", "x"] for i in range(10)})
        paginas[ra.ARCOM_LISTA] = ""
        assert (await ra.comprobar_arcom(http, pausa=0))["ok"] is False
    with db.pool().connection() as con:
        con.execute("DELETE FROM radiodifusion_fuentes WHERE fuente = 'arcom'")
        con.execute("DELETE FROM radiodifusion_parches")


def test_api_actualizacion(cli, monkeypatch):  # noqa: F811
    j = cli.get("/api/radiodifusion/actualizacion").json()
    assert "proxima_comprobacion" in j and "version_datos" in j
    monkeypatch.setenv("MG_ADMIN_SUBS", "otra")
    assert cli.post("/api/radiodifusion/actualizacion").status_code == 403


async def test_actualizacion_mcp_y_asistente(api_simulada, monkeypatch):  # noqa: F811
    from meteoguilda import assistant_tools as at, mcp_server
    await mcp_server.broadcast_data_updates()
    assert api_simulada.vistas[-1].url.path == "/api/radiodifusion/actualizacion"
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append(path)
        return {"version_datos": "2026-12", "fuentes_datos": {"x": 1}, "comprobaciones": []}
    monkeypatch.setattr(at, "_api", api)
    r = await at.ejecutar(at.Entorno(app=None, http=None, sub=None), "datos_radio", {})
    assert r["ok"] and llamadas == ["/api/radiodifusion/actualizacion"] and "fuentes_datos" not in r["resultado"]
