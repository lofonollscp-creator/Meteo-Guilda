"""Panel de salud para quien administra (solo con MG_ADMIN_TOKEN): estado de las fuentes y de los procesos de fondo en un vistazo.
Solo agregados (recuentos, edades, cuotas); nunca datos de personas ni claves."""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from . import avisos, db, meteocat, uso_ia, vigilante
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
