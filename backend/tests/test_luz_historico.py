"""Paquete J: histórico del precio de la luz (mapa de calor) y alertas de luz (API, MCP y asistente)."""
from datetime import datetime, timedelta, timezone

import pytest

from meteoguilda import alertas, luz_historico, mcp_server
from meteoguilda import assistant_tools as at
from tests.test_mcp_herramientas_be import api_simulada  # noqa: F401

UTC = timezone.utc


def _lista(desde_utc: datetime, horas: int, precio) -> list[dict]:
    return [{"utc": (desde_utc + timedelta(hours=i)).strftime("%Y-%m-%dT%H"), "eur_kwh": precio(i)} for i in range(horas)]


def test_mapa_de_calor():
    # 9 días desde el 1-ene-2031 00:00 hora peninsular (23:00 UTC del 31-dic): días pasados a 0,10 salvo las 03 h (0,05); hoy (8-ene) a 0,12
    inicio = datetime(2030, 12, 31, 23, tzinfo=UTC)

    def precio(i):
        dia, h = divmod(i, 24)
        if dia >= 7:
            return 0.12
        return 0.05 if h == 3 else 0.20 if h == 20 else 0.10
    ahora = datetime(2031, 1, 8, 11, tzinfo=UTC)
    m = luz_historico.mapa_calor(_lista(inicio, 9 * 24, precio), ahora, 7)
    assert m["n_dias"] == 7 and [d["fecha"] for d in m["dias"]][0] == "2031-01-01"
    hoy = next(d for d in m["dias"] if d["es_hoy"])
    assert hoy["fecha"] == "2031-01-08" and hoy["media"] == 0.12
    fut = next(d for d in m["dias"] if d["es_futuro"])
    assert fut["fecha"] == "2031-01-09"
    assert m["media_por_hora"][3] == 0.05 and m["media_por_hora"][20] == 0.2 and 3 in m["horas_baratas"] and 20 in m["horas_caras"]
    assert m["dias"][0]["horas"][3] == 0.05 and m["dias"][0]["dia_semana"] == "miércoles"
    media = m["media_periodo_eur_kwh"]
    assert media == pytest.approx((0.05 + 0.20 + 22 * 0.10) / 24, abs=1e-4)
    assert m["frente_a_media_pct"]["hoy"] == round(100 * (0.12 - media) / media)
    assert m["frase"].startswith("Hoy la luz está") and "más cara" in m["frase"] and "las 03" in m["frase"]


def test_frase_sin_datos_y_en_la_media():
    assert luz_historico.frase({}, [], 0) == "Aún no hay histórico del precio de la luz."
    assert "en la media" in luz_historico.frase({"hoy": 1}, [], 7)
    assert luz_historico.frase({}, [5], 7) == "La hora que suele salir más barata es las 05 h."


def _dia(precios_locales: list[float], dia_local: str = "2031-01-08") -> list[dict]:
    """24 precios de un día en hora peninsular (invierno, UTC+1)."""
    base = datetime.fromisoformat(dia_local + "T00:00").replace(tzinfo=UTC) - timedelta(hours=1)
    return _lista(base, len(precios_locales), lambda i: precios_locales[i])


def test_aviso_barata_solo_al_empezar_el_bloque():
    ps = [0.10] * 24
    ps[14], ps[15] = 0.04, 0.05                              # bloque más barato de 2 h: 14–16 h
    lista = _dia(ps)
    a = luz_historico.aviso("barata", 0.1, 21, 2, lista, datetime(2031, 1, 8, 13, 5, tzinfo=UTC))     # 14:05 peninsular
    assert a and "14:00 a 16:00" in a["cuerpo"] and a["valor"] == 0.045
    assert luz_historico.aviso("barata", 0.1, 21, 2, lista, datetime(2031, 1, 8, 14, 5, tzinfo=UTC)) is None   # 15:05: ya empezó
    assert luz_historico.aviso("barata", 0.1, 21, 2, lista, datetime(2031, 1, 8, 8, 0, tzinfo=UTC)) is None
    assert luz_historico.aviso("barata", 0.1, 21, 2, None, datetime(2031, 1, 8, 13, tzinfo=UTC)) is None


def test_aviso_umbral():
    ps = [0.15] * 24
    ps[10:13] = [0.08, 0.07, 0.09]
    lista = _dia(ps)
    a = luz_historico.aviso("umbral", 0.09, 21, 2, lista, datetime(2031, 1, 8, 9, 30, tzinfo=UTC))   # 10:30
    assert a["titulo"] == "La luz está a 0,080 €/kWh" and "hasta las 13:00" in a["cuerpo"]
    assert luz_historico.aviso("umbral", 0.09, 21, 2, lista, datetime(2031, 1, 8, 13, 30, tzinfo=UTC)) is None


def test_aviso_manana():
    hoy = [0.10] * 24
    man = [0.12] * 24
    man[4], man[5], man[19] = 0.06, 0.07, 0.25
    lista = _dia(hoy) + _dia(man, "2031-01-09")
    assert luz_historico.aviso("manana", 0.1, 21, 2, lista, datetime(2031, 1, 8, 18, tzinfo=UTC)) is None     # 19 h < 21 h
    a = luz_historico.aviso("manana", 0.1, 21, 2, lista, datetime(2031, 1, 8, 20, 30, tzinfo=UTC))
    assert "a las 04:00 (0,060 €/kWh)" in a["cuerpo"] and "a las 19:00 (0,250)" in a["cuerpo"] and "de 04:00 a 06:00" in a["cuerpo"]
    assert luz_historico.aviso("manana", 0.1, 21, 2, _dia(hoy), datetime(2031, 1, 8, 20, 30, tzinfo=UTC)) is None   # aún sin precios de mañana


async def test_alerta_luz_en_el_vigilante():
    ps = [0.10] * 24
    ps[14], ps[15] = 0.04, 0.05

    async def precios():
        return _dia(ps)
    f = alertas.Fuentes(resumen=None, mar=None, tropo=None, solar=None, pasos=None, avisos=None, precios=precios)
    prm = alertas.validar("luz", {"modo": "barata"})
    a = {"tipo": "luz", "params": prm, "id": 9}
    out = await alertas.evaluar(a, alertas._Memo(f), {"zona": "Europe/Madrid"}, datetime(2031, 1, 8, 13, 5, tzinfo=UTC))
    assert len(out) == 1 and out[0]["clave"] == "luz:9:2031-01-08" and out[0]["titulo"].startswith("Empieza la luz más barata")
    assert "luz" in alertas.TIPOS and alertas.MODELOS["luz"](**{"modo": "umbral", "umbral": 0.08}).umbral == 0.08


async def test_mcp_luz(api_simulada):  # noqa: F811
    await mcp_server.electricity_price_history(days=14)
    assert api_simulada.vistas[-1].url.path == "/api/energia/historico" and api_simulada.vistas[-1].url.params["dias"] == "14"


async def test_asistente_luz(monkeypatch):
    llamadas = []

    async def api(env, method, path, cuenta=False, **kw):
        llamadas.append((path, kw.get("params")))
        return {"frase": "Hoy la luz está 12 % más barata…", "dias": [{"fecha": "2031-01-08", "horas": [0.1] * 24, "media": 0.1, "es_hoy": True}],
                "horas_baratas": [3, 4, 5], "frente_a_media_pct": {"hoy": -12}}
    monkeypatch.setattr(at, "_api", api)
    env = at.Entorno(app=None, http=None, sub=None)
    r = await at.ejecutar(env, "historico_luz", {"dias": "40"})
    assert r["ok"] and llamadas[-1] == ("/api/energia/historico", {"dias": 31}) and "horas" not in r["resultado"]["dias"][0]
    assert r["resultado"]["horas_baratas"] == [3, 4, 5]
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "luz", "modo": "umbral", "umbral": "10 céntimos"})
    al = r["resultado"] if "params" in (r.get("resultado") or {}) else r["tarjeta"]["alerta"]
    assert al["tipo"] == "luz" and al["params"] == {"modo": "umbral", "umbral": 0.1}
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "luz", "modo": "mañana"})
    assert r["tarjeta"]["alerta"]["params"] == {"modo": "manana"}
    r = await at.ejecutar(env, "crear_alerta", {"tipo": "luz", "modo": "nunca"})
    assert not r["ok"]
    assert "historico_luz" in at.catalogo_texto()
