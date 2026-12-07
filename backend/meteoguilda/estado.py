"""Panel de salud para quien administra (solo con MG_ADMIN_TOKEN): estado de las fuentes y de los procesos de fondo en un vistazo.
Solo agregados (recuentos, edades, cuotas); nunca datos de personas ni claves."""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from . import aemet_limite, avisos, db, meteocat, uso_ia, vigilante
from .cuota import cuota
from .db import pool


def _uno(sql: str, *args) -> dict:
    try:
        with pool().connection() as con:
            return con.execute(sql, list(args)).fetchone() or {}
    except Exception:  # noqa: BLE001
        return {}


def _edad(ts) -> int | None:
    return None if ts is None else max(0, int((datetime.now(timezone.utc) - ts).total_seconds()))


def estado() -> dict:
    ahora = datetime.now(timezone.utc)
    base_ok = db.available()          # primero: sin base, no se espera el tiempo límite del pool en cada consulta
    mes, dia = meteocat._consumo(ahora) if base_ok else (None, None)
    _q = _uno if base_ok else (lambda *a: {})
    # subconsultas sobre el índice obs_ts (antes, un count(*) FILTER recorría la tabla entera: 80 ms con 600 000 filas, ahora ~15 ms)
    obs = _q("SELECT (SELECT max(ts) FROM obs) AS ult, (SELECT min(ts) FROM obs) AS primero, "
               "(SELECT count(*) FROM obs WHERE ts > now() - interval '1 hour') AS h1, (SELECT count(*) FROM obs WHERE ts > now() - interval '24 hours') AS d1")
    pos = _q("SELECT (SELECT max(ts) FROM aprs_estaciones) AS ult, (SELECT count(*) FROM aprs_estaciones) AS estaciones")
    om = cuota.estado()
    ver = _q("SELECT count(*) AS total, count(obs_c) AS verificadas, count(DISTINCT modelo) AS modelos, max(emitida) AS ult, "
             "count(*) FILTER (WHERE metodo_obs IS NULL AND obs_c IS NOT NULL) AS metodo_antiguo, count(*) FILTER (WHERE modelo = 'conjunto') AS conjunto FROM verif_pred")
    rep = _q("SELECT count(*) FILTER (WHERE estado = 'ok') AS ok, count(*) FILTER (WHERE estado <> 'ok') AS excluidas, max(actualizada) AS ult FROM aprs_reputacion")
    push = _q("SELECT (SELECT count(*) FROM push_subs) AS dispositivos, (SELECT count(*) FROM push_cola WHERE enviada IS NULL) AS pendientes, "
                "(SELECT max(enviada) FROM push_cola) AS ult_envio")
    out = {
        "hora": ahora.strftime("%Y-%m-%dT%H:%MZ"),
        "claves": {k: bool(os.environ.get(v)) for k, v in {"aemet": "AEMET_API_KEY", "meteocat": "METEOCAT_API_KEY", "vapid": "MG_VAPID_PRIVATE_KEY"}.items()},
        "ponderar_media": os.environ.get("MG_PONDERAR") == "1",
        "postproceso": os.environ.get("MG_POSTPROCESO", "1") != "0",
        "aprs": {"ultimo_paquete_hace_s": _edad(obs.get("ult")), "paquetes_ultima_hora": obs.get("h1"), "paquetes_24h": obs.get("d1"),
                 "observacion_mas_antigua_hace_dias": None if obs.get("primero") is None else round(_edad(obs["primero"]) / 86400, 1),
                 "ultima_posicion_hace_s": _edad(pos.get("ult")), "estaciones_en_mapa": pos.get("estaciones")},
        "base_datos": {"responde": base_ok, "pool": db.estado_pool()},
        "open_meteo": {"consultas_estimadas_24h": om["consultas_estimadas"]["dia"], "consultas_estimadas_ultimo_minuto": om["consultas_estimadas"]["minuto"],
                       "peticiones_24h": om["peticiones"]["dia"], "porcentaje": om["porcentaje"], "limites": om["limites"], "margen": om["margen"],
                       "frenado": om["frenado"], "motivo": om["motivo"], "rechazadas_429": om["rechazadas_429"],
                       "evitadas": om["peticiones_evitadas"], "evitadas_por_margen": om["evitadas_por_margen"]},
        "avisos_aemet": {"edad_cache_s": None if not avisos._cache[0] else int(time.time() - avisos._cache[0]), "avisos_vigentes": len(avisos._cache[1]),
                         "espera_reintento_s": max(0, int(avisos._hasta - time.time()))},
        "aemet": aemet_limite.estado(),
        "meteocat": {"consultas_mes": mes, "tope_mes": meteocat.MAX_MES, "consultas_hoy": dia, "tope_dia": meteocat.MAX_DIA},
        "verificacion": {"registros": ver.get("total"), "comparados": ver.get("verificadas"), "modelos": ver.get("modelos"), "ultimo_registro_hace_s": _edad(ver.get("ult")),
                         "pendientes_de_reverificar": ver.get("metodo_antiguo"), "registros_conjunto": ver.get("conjunto")},
        "reputacion_aprs": {"buenas": rep.get("ok"), "excluidas": rep.get("excluidas"), "calculada_hace_s": _edad(rep.get("ult"))},
        "asistente": uso_ia.resumen() if base_ok else {},
        "push": {"dispositivos": push.get("dispositivos"), "pendientes": push.get("pendientes"), "ultimo_envio_hace_s": _edad(push.get("ult_envio"))},
    }
    out["alertas"] = vigilante.alertas(out)
    out["semaforo"] = vigilante.semaforo(out["alertas"])
    return out


def aemet_publico() -> dict:
    """Estado de AEMET para cualquiera: si limita las consultas, hasta cuándo y de cuándo son los avisos guardados."""
    a = aemet_limite.estado()
    edad = None if not avisos._cache[0] else round((time.time() - avisos._cache[0]) / 60)
    return {"limitada": a["limitada"], "hasta": datetime.fromtimestamp(a["hasta"], timezone.utc).isoformat(timespec="minutes") if a.get("hasta") else None,
            "avisos_guardados_hace_min": edad, "avisos_vigentes": len(avisos._cache[1]) if avisos._cache[0] else None}


def _frase_publica(om: dict, aprs_s: int | None, cob: dict, aemet: dict | None = None) -> tuple[str, str]:
    """(nivel ok|aviso|mal, frase) para quien usa la app."""
    if om.get("frenado"):
        return "mal", ("Las previsiones salen de datos guardados: Open-Meteo ha llegado a su límite de consultas hasta "
                       + (time.strftime("%H:%M UTC", time.gmtime(om["frenado_hasta"])) if om.get("frenado_hasta") else "más tarde") + ".")
    if aemet and aemet.get("limitada"):
        edad = aemet.get("avisos_guardados_hace_min")
        cuando = f" (avisos comprobados hace {edad} min)" if edad is not None else ""
        hora = aemet["hasta"][11:16] + " UTC" if aemet.get("hasta") else "en unos minutos"
        return "aviso", f"AEMET limita las consultas: sus avisos, observaciones y previsión salen de lo guardado{cuando}; se vuelve a preguntar a las {hora}."
    if max(om.get("porcentaje", {}).values() or [0]) >= 70:
        return "aviso", "Vamos justos de consultas de previsión: puede que algunas tarden o salgan de datos guardados."
    if aprs_s is not None and aprs_s > 1800:
        return "aviso", "Las estaciones APRS no envían datos desde hace más de media hora; el resto funciona."
    pend = (cob.get("repetidores", {}).get("pendientes") or 0) + (cob.get("radiodifusion", {}).get("pendientes") or 0)
    if pend:
        return "ok", f"Todo funciona. Quedan {pend} coberturas de radio por calcular (se hacen poco a poco en segundo plano)."
    return "ok", "Todo funciona con normalidad."


def publico() -> dict:
    """Estado del servicio para cualquier persona con sesión: cuota de previsiones, coberturas de radio, repetidores y APRS.
    Sin datos de personas, claves ni detalles internos."""
    from . import radiodifusion
    base_ok = db.available()
    _q = _uno if base_ok else (lambda *a: {})
    om = cuota.estado()
    obs = _q("SELECT max(ts) AS ult FROM obs")
    rep = _q("SELECT count(*) AS total, count(coverage) AS cob, max(updated_at) AS sync FROM repeaters")
    try:
        rd_total = sum(1 for s in radiodifusion.datos()["sitios"] if radiodifusion.calculable(s))
        rd_hechas = len(radiodifusion.coberturas()) if base_ok else None
    except Exception:  # noqa: BLE001
        rd_total, rd_hechas = None, None
    cob = {"repetidores": {"calculadas": rep.get("cob"), "total": rep.get("total"),
                           "pendientes": (rep["total"] - rep["cob"]) if rep.get("total") is not None else None},
           "radiodifusion": {"calculadas": rd_hechas, "total": rd_total,
                             "pendientes": (rd_total - rd_hechas) if rd_total is not None and rd_hechas is not None else None}}
    aprs_s = _edad(obs.get("ult"))
    aemet = aemet_publico()
    try:
        from . import rendimiento
        rend = rendimiento.breve()
    except Exception:  # noqa: BLE001
        rend = None
    nivel, frase = _frase_publica(om, aprs_s, cob, aemet)
    return {"nivel": nivel, "frase": frase, "hora": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "base_datos": base_ok, "rendimiento": rend,
            "previsiones": {"porcentaje_cuota": om["porcentaje"], "datos_guardados": om["frenado"],
                            "hasta": datetime.fromtimestamp(om["frenado_hasta"], timezone.utc).isoformat(timespec="minutes") if om.get("frenado_hasta") else None,
                            "motivo": om.get("motivo"), "reserva_para_personas_pct": round(100 * (om["margen"] - om.get("reserva_fondo", 0.5)))},
            "coberturas": cob, "repetidores": {"total": rep.get("total"), "sincronizados_hace_h": None if not rep.get("sync") else round(_edad(rep["sync"]) / 3600, 1)},
            "aprs": {"ultimo_dato_hace_min": None if aprs_s is None else round(aprs_s / 60)}, "aemet": aemet,
            "satelites": {"orbitas_hace_h": _orbitas_h()}}


def _orbitas_h() -> float | None:
    """Horas desde la última descarga de órbitas (TLE) en este proceso; None si aún no se han pedido."""
    try:
        from . import satellites
        return satellites.edad_h()
    except Exception:  # noqa: BLE001
        return None
