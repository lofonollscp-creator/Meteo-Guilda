"""Paquete M: previsión más certera. Modelos duplicados fuera, familias, pesos de viento y lluvia, ajuste de las primeras horas con lo
medido, previsión oficial de AEMET, fiabilidad y una IA más asertiva (API, MCP y asistente)."""
from datetime import datetime, timedelta, timezone

import pytest

from meteoguilda import ai, aemet_prevision, contraste, main, mcp_server, openmeteo, postproceso, verif
from meteoguilda import assistant_tools as at
from tests.test_mcp_herramientas_be import _ctx, api_simulada  # noqa: F401

UTC = timezone.utc


def _raw(series: dict[str, list[float]], viento: dict[str, list[float]] | None = None, n: int = 48) -> dict:
    base = datetime(2031, 1, 6, 0, 0)
    h: dict = {"time": [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)]}
    for m, s in series.items():
        h[f"temperature_2m_{m}"] = s
        h[f"wind_speed_10m_{m}"] = (viento or {}).get(m, [3.0 + (i % 5) for i in range(n)])
        h[f"precipitation_{m}"] = [0.0] * n
    return {"utc_offset_seconds": 0, "elevation": 100, "hourly": h}


def test_modelos_nuevos_y_sin_metno():
    assert {"ecmwf_ifs", "ncep_aigfs025", "cma_grapes_global"} <= set(openmeteo.MODELS) and "metno_seamless" not in openmeteo.MODELS
    assert openmeteo.MODELS.index("ecmwf_ifs") < openmeteo.MODELS.index("knmi_seamless") < openmeteo.MODELS.index("dmi_seamless")
    assert all(m in openmeteo.MODEL_LABELS for m in openmeteo.MODELS) and "metno_seamless" in openmeteo.MODEL_LABELS   # el histórico sigue teniendo nombre


def test_quitar_duplicados():
    ifs = [10 + (i % 7) * 0.5 for i in range(48)]
    raw = _raw({"ecmwf_ifs": ifs, "knmi_seamless": list(ifs), "dmi_seamless": list(ifs), "icon_seamless": [x + 1 for x in ifs]},
               viento={m: [2.0 + (i % 3) for i in range(48)] for m in ("ecmwf_ifs", "knmi_seamless", "dmi_seamless", "icon_seamless")})
    r = openmeteo.quitar_duplicados(raw)
    assert r["duplicados"] == {"knmi_seamless": "ecmwf_ifs", "dmi_seamless": "ecmwf_ifs"}
    assert not any(k.endswith(("_knmi_seamless", "_dmi_seamless")) for k in r["hourly"]) and "temperature_2m_icon_seamless" in r["hourly"]
    s = openmeteo.summarize(r, now=datetime(2031, 1, 6, 0, 0, tzinfo=UTC))
    assert s["duplicados"] == r["duplicados"] and set(s["models"]) == {"ecmwf_ifs", "icon_seamless"}
    plano = _raw({"ecmwf_ifs": [10.0] * 48, "knmi_seamless": [10.0] * 48})                    # constante: no prueba que sea copia
    assert openmeteo.quitar_duplicados(plano) is plano
    casi = _raw({"ecmwf_ifs": ifs, "knmi_seamless": [x + 0.3 for x in ifs]})
    assert "duplicados" not in openmeteo.quitar_duplicados(casi)


def test_familias_y_pesos_de_viento_en_la_media():
    raw = _raw({"ecmwf_ifs025": [10.0] * 48, "ecmwf_ifs": [10.0] * 48, "gfs_seamless": [16.0] * 48},
               viento={"ecmwf_ifs025": [1.0] * 48, "ecmwf_ifs": [1.0] * 48, "gfs_seamless": [4.0] * 48})
    now = datetime(2031, 1, 6, 0, 0, tzinfo=UTC)
    t = openmeteo.summarize(raw, now=now)["steps"][0]["temperature_2m"]
    assert t["mean"] == 13.0 and t["ponderada"] is True                                    # ECMWF cuenta una vez, no dos
    w = openmeteo.summarize(raw, now=now, pesos_var={"viento": {"gfs_seamless": 2.0}})["steps"][0]["wind_speed_10m"]
    assert w["mean"] == pytest.approx((0.5 + 0.5 + 8.0) / 3, abs=0.05)
    uno = openmeteo.summarize(_raw({"icon_seamless": [10.0] * 48, "gfs_seamless": [12.0] * 48}), now=now)["steps"][0]["temperature_2m"]
    assert uno["mean"] == 11.0 and "ponderada" not in uno


def test_pesos_de_viento_y_lluvia():
    ahora = datetime(2031, 1, 20, tzinfo=UTC)
    filas = []
    for i in range(20):
        v = ahora - timedelta(hours=6 * i + 1)
        filas += [{"modelo": "a", "valida": v, "ev": 2.0, "fl": 0},                          # sesgo fijo (anemómetro): no penaliza
                  {"modelo": "b", "valida": v, "ev": 2.0 if i % 2 else -2.0, "fl": i % 2},
                  {"modelo": "c", "valida": v, "ev": 1.0 if i % 2 else -1.0, "fl": 1 if i % 4 == 0 else 0}]
    p = postproceso.calcular_variables(filas, ahora)
    assert p["viento"]["a"] == 2.0 and p["viento"]["b"] == 0.5 and p["viento"]["a"] > p["viento"]["c"] > p["viento"]["b"]
    assert p["lluvia"]["a"] == 2.0 and p["lluvia"]["c"] >= p["lluvia"]["b"] and p["fallo_lluvia_pct"]["b"] == 50 and p["fallo_lluvia_pct"]["a"] == 5
    assert postproceso.calcular_variables(filas[:6], ahora)["viento"] is None                # pocas comparaciones
    assert postproceso.para_resumen({"viento": {"a": 2.0}, "lluvia": None}) == {"viento": {"a": 2.0}} and postproceso.para_resumen(None) is None
    r = postproceso.resumen_variables({**p, "control": {"viento": None, "lluvia": None}})
    assert r["viento"][0]["modelo"] == "a" and r["viento"][0]["error_tipico_ms"] == 0.5 and "lluvia" in r


def test_media_de_guilda_para_verificar():
    assert verif._ponderada({"ecmwf_ifs025": 10.0, "ecmwf_ifs": 10.0, "gfs_seamless": 16.0}, None) == 13.0
    assert verif._ponderada({"icon_seamless": 2.0, "gfs_seamless": 4.0}, {"gfs_seamless": 3.0}) == 3.5 and verif._ponderada({}, None) is None


def _ctx_tramos(temps=(15.0, 15.0, 15.0, 15.0, 15.0)):
    base = datetime(2031, 1, 6, 9, 0)
    return {"tramos": [{"time": (base + timedelta(hours=3 * i)).strftime("%Y-%m-%dT%H:%M"), "confianza": "alta",
                        "temp_c": {"mean": t, "min": t - 1, "max": t + 1}} for i, t in enumerate(temps)]}


def test_ajuste_de_las_primeras_horas():
    c = {**_ctx_tramos(), "estaciones_cercanas": [{"temp_c": 17.0, "dist_km": 4, "fuente": "XEMA"}, {"temp_c": 17.5, "dist_km": 9, "fuente": "APRS"}]}
    contraste.aplicar(c)
    aj = c["contraste"]["ajuste"]
    assert aj["dif_c"] == 2.2 and len(aj["tramos"]) == 3 and "2 estaciones" in aj["nota"]
    assert [t["temp_c"]["mean"] for t in c["tramos"]] == [16.3, 15.5, 15.2, 15.0, 15.0]
    assert c["tramos"][0]["temp_c"]["ajuste_obs_c"] == 1.3 and c["tramos"][0]["temp_c"]["max"] == 16.3
    lejos = {**_ctx_tramos(), "estaciones_cercanas": [{"temp_c": 17.0, "dist_km": 4}, {"temp_c": 21.0, "dist_km": 9}]}    # no se ponen de acuerdo
    contraste.aplicar(lejos)
    assert "ajuste" not in lejos["contraste"] and lejos["tramos"][0]["temp_c"]["mean"] == 15.0
    una = {**_ctx_tramos(), "estaciones_cercanas": [{"temp_c": 17.0, "dist_km": 4}]}
    contraste.aplicar(una)
    assert "ajuste" not in una["contraste"]
    mucha = {**_ctx_tramos(), "estaciones_cercanas": [{"temp_c": 20.0, "dist_km": 4}, {"temp_c": 20.5, "dist_km": 6}]}       # > 3 °C: cosa de la estación
    contraste.aplicar(mucha)
    assert "ajuste" not in mucha["contraste"] and mucha["contraste"]["acuerdo"] == "bajo"


AEMET_DIA = {"fecha": "2031-01-07T00:00:00", "temperatura": {"maxima": 17, "minima": 10},
             "probPrecipitacion": [{"value": 5, "periodo": "00-24"}, {"value": 5, "periodo": "00-06"}, {"value": 0, "periodo": "06-12"},
                                   {"value": 0, "periodo": "12-18"}, {"value": 0, "periodo": "18-24"}],
             "estadoCielo": [{"value": "12", "periodo": "00-24", "descripcion": "Poco nuboso"}],
             "viento": [{"direccion": "NE", "velocidad": 20, "periodo": "00-24"}],
             "rachaMax": [{"value": "35", "periodo": "00-24"}, {"value": "", "periodo": "00-06"}],
             "cotaNieveProv": [{"value": "", "periodo": "00-24"}]}
LEJANO = {"fecha": "2031-01-10T00:00:00", "temperatura": {"maxima": 15, "minima": 8},
          "probPrecipitacion": [{"value": 30, "periodo": "00-12"}, {"value": 70, "periodo": "12-24"}], "estadoCielo": [{"value": "15", "descripcion": "Muy nuboso"}],
          "viento": [{"direccion": "O", "velocidad": 15}], "rachaMax": [], "cotaNieveProv": [{"value": "1200", "periodo": "00-24"}]}


def test_aemet_municipio_y_prevision():
    lista = aemet_prevision.leer_municipios([{"id": "id08172", "nombre": "Premià de Mar", "latitud_dec": "41.4896", "longitud_dec": "2.3566", "url": "premia-de-mar-id08172"},
                                             {"id": "id08121", "nombre": "Mataró", "latitud_dec": "41.54", "longitud_dec": "2.44"}, {"id": "roto"}])
    assert [m["id"] for m in lista] == ["08172", "08121"]
    m = aemet_prevision.cercano(lista, 41.49, 2.36)
    assert m["id"] == "08172" and m["dist_km"] < 1 and aemet_prevision.cercano(lista, 40.4, -3.7) is None
    p = aemet_prevision.leer_prevision([{"nombre": "Premià de Mar", "prediccion": {"dia": [AEMET_DIA, LEJANO]}}], m)
    d0, d1 = p["dias"]
    assert d0 == {"fecha": "2031-01-07", "temp_min_c": 10.0, "temp_max_c": 17.0, "prob_lluvia_pct": 5.0,
                  "prob_lluvia_6h_pct": {"00-06": 5.0, "06-12": 0.0, "12-18": 0.0, "18-24": 0.0}, "cielo": "Poco nuboso", "viento_kmh": 20.0,
                  "viento_dir": "NE", "racha_max_kmh": 35.0, "cota_nieve_m": None}
    assert d1["prob_lluvia_pct"] == 70 and d1["cielo"] == "Muy nuboso" and d1["cota_nieve_m"] == 1200 and d1["viento_dir"] == "O"
    assert p["enlace"].endswith("premia-de-mar-id08172") and aemet_prevision.leer_prevision([], m) is None
    comp = aemet_prevision.comparar(p, [{"fecha": "2031-01-07", "temp_max_c": 18, "temp_min_c": 9, "lluvia_mm": 0.0},
                                        {"fecha": "2031-01-10", "temp_max_c": 10, "temp_min_c": 8, "lluvia_mm": 3.0}])
    assert [c["coinciden"] for c in comp] == [True, False] and comp[0]["aemet_temp_max_c"] == 17.0
    assert aemet_prevision._json(b'{"a": "Premi\xe0"}') == {"a": "Premi\u00e0"} and aemet_prevision._json('{"a": "Premià"}'.encode()) == {"a": "Premià"}


async def test_aemet_sin_clave_no_pide_nada(monkeypatch):
    monkeypatch.delenv("AEMET_API_KEY", raising=False)
    assert await aemet_prevision.prevision(None, 41.49, 2.36) is None


def test_fiabilidad_y_su_frase(monkeypatch):
    def fila(m, mae, sesgo=0.0, n=40, acierto=None):
        x = {"modelo": m, "etiqueta": openmeteo.MODEL_LABELS.get(m, m), "n": n, "mae": mae, "sesgo": sesgo}
        if acierto is not None:
            x["acierto_lluvia_pct"] = acierto
        return x
    v30 = {"temperatura": {"oficial": [fila("guilda", 1.18, 0.2), fila("icon_seamless", 1.3), fila("media", 1.4)], "aprs": []},
           "viento": {"oficial": [fila("guilda", 1.6), fila("gfs_seamless", 1.7), fila("media", 1.9)], "aprs": []},
           "lluvia": {"oficial": [fila("guilda", 0.1, acierto=88), fila("media", 0.1, acierto=85), fila("icon_seamless", 0.1, acierto=90),
                                  fila("gfs_seamless", 0.1, acierto=80)], "aprs": []}}
    monkeypatch.setattr(verif, "metricas", lambda lugares, lead_h=24, min_n=3: {"ventanas": {"30d": v30}, "probabilistica": {"bss": 0.21, "brier": 0.08, "n": 300}})
    f = verif.fiabilidad("premia")
    assert f["temperatura"] == {"error_temp_c": 1.2, "sesgo_temp_c": 0.2, "n": 40, "mejora_vs_media_temp_c": 0.22}
    assert f["viento"]["error_viento_kmh"] == 6 and f["viento"]["mejora_vs_media_viento_kmh"] == 1.1
    assert f["lluvia"] == {"acierto_lluvia_pct": 88, "n": 40, "acierto_media_simple_pct": 85}
    assert f["mejor_modelo"] == {"temperatura": "DWD ICON", "viento": "NOAA GFS", "lluvia": "DWD ICON"} and f["probabilidad_lluvia"]["bss"] == 0.21
    assert verif.frase_fiabilidad(f) == ("Aquí, a 24 h vista, la temperatura suele fallar ±1,2 °C, el viento ±6 km/h y acierta si llueve o no "
                                         "el 88 % de las horas (últimos 30 días).")
    vacio = {"temperatura": {"oficial": [], "aprs": []}, "viento": {"oficial": [], "aprs": []}, "lluvia": {"oficial": [], "aprs": []}}
    monkeypatch.setattr(verif, "metricas", lambda lugares, lead_h=24, min_n=3: {"ventanas": {"30d": vacio}, "probabilistica": None})
    assert verif.fiabilidad("premia") is None and verif.frase_fiabilidad(None) is None


def test_la_ia_puede_dar_probabilidades_y_aciertos():
    ctx = {"probabilidades": {"dias": [{"fecha": "2031-01-07", "prob_lluvia_1mm_pct": 70}]}, "fiabilidad": {"lluvia": {"acierto_lluvia_pct": 88},
           "temperatura": {"error_temp_c": 1.2}}}
    assert ai.unsupported_numbers("Un 70 % de que llueva el martes; aquí acierta el 88 % de las horas y falla ±1,2 °C.", ctx) == []
    assert ai.unsupported_numbers("Un 40 % de que llueva.", ctx) == ["40 %"]
    assert "ASERTIVO" in ai.SYSTEM and "oficial_aemet" in ai.SYSTEM and "contraste.ajuste" in ai.SYSTEM


def test_probabilidades_para_el_contexto():
    ens = {"miembros": 122, "dias": [{"fecha": "2031-01-07", "lluvia": {"p_1": 70, "p_10": 20}, "tmax": {"p10": 14.0, "p90": 18.0}}],
           "pasos": [{"time": f"2031-01-06T{h:02d}:00", "lluvia": {"p_02": 30}, "racha": {"p_50": 5}} for h in range(0, 30, 3)]}
    p = main._probabilidades(ens)
    assert p["dias"] == [{"fecha": "2031-01-07", "prob_lluvia_1mm_pct": 70, "prob_lluvia_10mm_pct": 20, "temp_max_p10_c": 14.0, "temp_max_p90_c": 18.0}]
    assert len(p["proximas_24h"]) == 8 and p["proximas_24h"][0] == {"time": "2031-01-06T00:00", "prob_lluvia_pct": 30, "prob_racha_50_pct": 5}
    assert main._probabilidades(None) is None


async def test_mcp_fiabilidad_y_oficial(api_simulada):  # noqa: F811
    nombres = {t.name for t in await mcp_server.mcp.list_tools()}
    assert {"forecast_reliability", "official_forecast"} <= nombres
    await mcp_server.forecast_reliability(lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].url.path == "/api/fiabilidad"
    await mcp_server.official_forecast(lat=41.49, lon=2.36)
    assert api_simulada.vistas[-1].url.path == "/api/oficial/aemet" and api_simulada.vistas[-1].url.params["lat"] == "41.49"


async def test_asistente_fiabilidad_y_oficial(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append(path)
        if path == "/api/fiabilidad":
            return {"disponible": True, "lugar": "Premià de Mar", "frase": "Aquí, a 24 h vista…", "temperatura": {"error_temp_c": 1.2}, "otra": 1}
        if path == "/api/oficial/aemet":
            return {"disponible": True, "municipio": "Premià de Mar", "dias": [{"fecha": f"2031-01-0{i}"} for i in range(1, 8)], "comparacion": [],
                    "coinciden_dias": 3, "dias_comparados": 4}
        if path == "/api/oficial":
            return {"disponible": False, "motivo": "fuera de Cataluña"}
        raise AssertionError(path)

    async def res(env, q):
        return {"name": "Premià de Mar", "lat": 41.49, "lon": 2.36}
    monkeypatch.setattr(at, "_api", api)
    monkeypatch.setattr(at, "resolver", res)
    env = at.Entorno(app=None, http=None, sub=None)
    r = await at.ejecutar(env, "fiabilidad", {"lugar": "Premià de Mar"})
    assert r["ok"] and r["resultado"]["fiabilidad"]["frase"] == "Aquí, a 24 h vista…" and "otra" not in r["resultado"]["fiabilidad"]
    assert r["resultado"]["oficial_aemet"]["coinciden_dias"] == 3 and len(r["resultado"]["oficial_aemet"]["dias"]) == 5
    r = await at.ejecutar(env, "prediccion_oficial", {"lugar": "Premià de Mar"})
    assert r["ok"] and r["resultado"]["fuente"] == "AEMET" and llamadas[-2:] == ["/api/oficial", "/api/oficial/aemet"]
    assert "fiabilidad" in at.catalogo_texto()
