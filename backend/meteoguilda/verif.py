"""Verificación de los modelos: ¿qué modelo ha acertado más la temperatura en cada lugar principal?

1) `registrar`: al bajar los datos de un lugar principal (4 veces al día: 00, 06, 12 y 18 UTC) se guarda la temperatura que cada modelo prevé a 12 y a 24 h.
2) `verificar`: cuando llega esa hora, se compara con la mediana de las estaciones oficiales cercanas (XEMA y METAR, ≤ 25 km, lectura de ±35 min).
3) `precision`: error absoluto medio (MAE) y sesgo de cada modelo en los últimos días. No se corrigen las cifras de los modelos: solo se enseña quién acierta.
4) Lugares extra (R4, nov-2026): cada persona puede pedir que se verifiquen hasta 5 lugares suyos (favoritos o Mi ubicación), con un tope global de
   MAX_EXTRA_TOTAL. Se registran a las mismas horas con UNA consulta por lugar cada 6 h, y solo si Open-Meteo va holgado (cuota del día < 60 % y sin freno).
5) `informe`: informe mensual por lugar (MAE, sesgo y comparaciones de cada modelo a 12 y 24 h, el que más acierta y cómo iba el mes anterior).
Nada de esto lanza excepciones: si la base de datos o las estaciones fallan, la previsión sigue igual."""
from __future__ import annotations

import asyncio
import logging
import statistics
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import openmeteo, sources
from .db import pool
from .places import PLACES

log = logging.getLogger("meteoguilda.verif")

LEADS = (12, 24)
HORAS_REGISTRO = (0, 6, 12, 18)       # UTC
RADIO_KM = 25
RADIO_AMPLIO_KM = 40                   # si a ≤ RADIO_KM no hay ninguna estación de altitud parecida (llanuras con pocas estaciones)
MIN_N = 8                              # comparaciones mínimas para publicar la precisión de un modelo
CONSERVAR_DIAS = 120


MAX_EXTRA_PERSONA = 5
MAX_EXTRA_TOTAL = 40
CUOTA_MAX_PCT = 60                     # no se gastan consultas en lugares extra si el día ya va por encima de este % del límite de Open-Meteo
_extras: tuple[float, dict[str, dict]] = (0.0, {})


def clave_extra(lat: float, lon: float) -> str:
    return f"x:{round(lat, 2):.2f},{round(lon, 2):.2f}"


def extras(refrescar: bool = False) -> dict[str, dict]:
    """Lugares extra que alguien quiere verificar: clave → {lat, lon, nombre} (caché de 5 min)."""
    global _extras
    if not refrescar and time.time() - _extras[0] < 300:
        return _extras[1]
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT e.clave, e.lat, e.lon, e.nombre FROM verif_extra e WHERE EXISTS (SELECT 1 FROM verif_extra_sub s WHERE s.clave = e.clave) "
                                "ORDER BY e.creado LIMIT %s", [MAX_EXTRA_TOTAL]).fetchall()
        _extras = (time.time(), {f["clave"]: {"lat": f["lat"], "lon": f["lon"], "nombre": f["nombre"]} for f in filas})
    except Exception as e:  # noqa: BLE001
        log.warning("verif.extras: %s", e)
    return _extras[1]


def lugar_de(lat: float, lon: float) -> str | None:
    for p in PLACES:
        if abs(p.lat - lat) < 1e-4 and abs(p.lon - lon) < 1e-4:
            return p.slug
    k = clave_extra(lat, lon)
    return k if k in extras() and abs(round(lat, 2) - lat) < 1e-4 and abs(round(lon, 2) - lon) < 1e-4 else None


def coords(lugar: str) -> tuple[float, float, str] | None:
    p = next((x for x in PLACES if x.slug == lugar), None)
    if p:
        return p.lat, p.lon, p.name
    e = extras().get(lugar)
    return (e["lat"], e["lon"], e["nombre"]) if e else None


LAPSE_C_KM = 6.5            # gradiente térmico estándar (°C por km de altitud) para llevar lo medido a la altitud del lugar


def _en(h: dict, var: str, i: int) -> dict[str, float]:
    return {m: float(c[i]) for m, c in openmeteo._named_cols(h, var) if i < len(c) and c[i] is not None}


def _ponderada(xs: dict[str, float], pesos: dict[str, float] | None) -> float | None:
    """Media como la de la web: pesos aprendidos × reparto entre modelos de la misma familia."""
    if not xs:
        return None
    fam = [openmeteo.FAMILIAS.get(m, m) for m in xs]
    w = {m: (pesos or {}).get(m, 1.0) / fam.count(openmeteo.FAMILIAS.get(m, m)) for m in xs}
    return round(sum(v * w[m] for m, v in xs.items()) / sum(w.values()), 2)


def _pseudo(raw: dict, lugar: str, i: int) -> dict[str, tuple[float, float | None, float | None]]:
    """Previsión combinada en el índice i, como (temperatura, viento, lluvia): «media» (media simple de los modelos) y «guilda» (temperatura
    corregida y ponderada, viento y lluvia ponderados: lo que enseña la web). Así se verifican como un modelo más."""
    from . import postproceso
    h = raw["hourly"]
    crudos = _en(h, "temperature_2m", i)
    if len(crudos) < 2:
        return {}
    viento, lluvia = _en(h, "wind_speed_10m", i), _en(h, "precipitation", i)
    simple = lambda xs: round(statistics.fmean(xs.values()), 2) if xs else None  # noqa: E731
    out = {"media": (round(statistics.fmean(crudos.values()), 2), simple(viento), simple(lluvia))}
    est = postproceso.estado(lugar)
    pv = postproceso.para_resumen(postproceso.pesos_variables(lugar)) or {}
    t = _ponderada(_en(postproceso.corregir(raw, est)["hourly"], "temperature_2m", i), est.get("pesos")) if est else _ponderada(crudos, None)
    out["guilda"] = (t, _ponderada(viento, pv.get("viento")), _ponderada(lluvia, pv.get("lluvia")))
    return out


def registrar(raw: dict, lugar: str, ahora: datetime | None = None) -> int:
    """Guarda lo que prevé cada modelo a 12 y 24 h (y la previsión combinada, como «guilda» y «media»). Devuelve las filas intentadas
    (0 si no toca registrar a esta hora)."""
    ahora = ahora or datetime.now(timezone.utc)
    if ahora.hour not in HORAS_REGISTRO:
        return 0
    try:
        h = raw["hourly"]; off = timedelta(seconds=raw.get("utc_offset_seconds", 0))
        alt = raw.get("elevation")
        i0 = openmeteo._start_index(raw, ahora); filas = []
        viento = dict(openmeteo._named_cols(h, "wind_speed_10m"))
        lluvia = dict(openmeteo._named_cols(h, "precipitation"))
        for lead in LEADS:
            i = i0 + lead
            if i >= len(h["time"]):
                continue
            valida = (openmeteo.parse_time(h["time"][i]) - off).replace(tzinfo=timezone.utc)
            val = lambda serie: float(serie[i]) if serie is not None and i < len(serie) and serie[i] is not None else None  # noqa: E731
            for modelo, serie in openmeteo._named_cols(h, "temperature_2m"):
                if i < len(serie) and serie[i] is not None:
                    filas.append((lugar, modelo, lead, valida, float(serie[i]), val(viento.get(modelo)), val(lluvia.get(modelo)), alt))
            for modelo, (t, v, ll) in _pseudo(raw, lugar, i).items():
                filas.append((lugar, modelo, lead, valida, t, v, ll, alt))
        with pool().connection() as con:
            for f in filas:
                con.execute("INSERT INTO verif_pred (lugar, modelo, lead_h, valida, pred_c, pred_viento, pred_lluvia, alt_lugar) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", f)
        return len(filas)
    except Exception as e:  # noqa: BLE001
        log.warning("verif.registrar %s: %s", lugar, e)
        return 0


def _pendientes(ahora: datetime) -> list[dict]:
    with pool().connection() as con:
        return con.execute("SELECT lugar, valida, max(alt_lugar) AS alt_lugar, bool_or(obs_c IS NULL) AS falta_oficial, bool_or(verificada_aprs IS NULL) AS falta_aprs "
                           "FROM verif_pred WHERE (obs_c IS NULL OR verificada_aprs IS NULL) AND valida <= %s AND valida > %s GROUP BY lugar, valida",
                           [ahora - timedelta(minutes=5), ahora - timedelta(minutes=100)]).fetchall()


def _mediana(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 2) if xs else None


def _aprs_cerca(lat: float, lon: float, valida: datetime, radio_km: float, margen_min: int) -> list:
    """Balizas APRS a ≤ radio_km con su lectura más próxima a `valida` que pasan el control de calidad espacial."""
    from . import qc
    from .aprs import WeatherObs
    with pool().connection() as con:
        filas = con.execute(
            "SELECT DISTINCT ON (callsign) callsign, ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon, temp_c, wind_ms, rain_1h_mm "
            "FROM obs WHERE ts BETWEEN %s AND %s AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) "
            "ORDER BY callsign, abs(extract(epoch FROM ts - %s))",
            [valida - timedelta(minutes=margen_min), valida + timedelta(minutes=margen_min), lon, lat, radio_km * 1000, valida]).fetchall()
    if not filas:
        return []
    from . import reputacion
    obs = [WeatherObs(callsign=f["callsign"], lat=f["lat"], lon=f["lon"], temp_c=f["temp_c"], wind_ms=f["wind_ms"], rain_1h_mm=f["rain_1h_mm"]) for f in filas]
    flags = qc.quality_flags(obs, reputacion.malas())
    return [o for o in obs if flags.get(o.callsign) == "ok"]


def _reducir(t: float | None, alt: float | None, alt_ref: float | None) -> float | None:
    """Temperatura llevada a la altitud de referencia con el gradiente estándar (sin altitudes, tal cual)."""
    if t is None or alt is None or alt_ref is None:
        return t
    return t + (alt - alt_ref) * LAPSE_C_KM / 1000


def medido_aprs(lat: float, lon: float, valida: datetime, radio_km: float = RADIO_KM, margen_min: int = 35,
                alts: dict | None = None, alt_ref: float | None = None) -> dict | None:
    """Lo que midieron las balizas APRS a ≤ radio_km en torno a `valida` (la lectura más cercana en el tiempo de cada estación, con control
    de calidad espacial): medianas de temperatura, viento medio (m/s) y lluvia de la última hora. Con `alts` ({(lat3, lon3): m}) y `alt_ref`,
    solo las balizas de altitud parecida y la temperatura reducida a `alt_ref`. None si no hay ninguna."""
    from . import altitudes
    ok = _aprs_cerca(lat, lon, valida, radio_km, margen_min)
    if alt_ref is not None and alts is not None:
        ok = [o for o in ok if sources.representativa(alts.get(altitudes._k(o.lat, o.lon)), alt_ref)]
    if not ok:
        return None
    alt_de = (lambda o: alts.get(altitudes._k(o.lat, o.lon))) if alts else (lambda o: None)  # noqa: E731
    return {"temp_c": _mediana([_reducir(o.temp_c, alt_de(o), alt_ref) for o in ok]), "viento_ms": _mediana([o.wind_ms for o in ok]),
            "lluvia_mm": _mediana([o.rain_1h_mm for o in ok]), "n": len(ok), "alt": _mediana([alt_de(o) for o in ok])}


def oficial_representativo(est: list[dict], valida: datetime, alt_ref: float | None, margen_min: int = 35) -> dict | None:
    """Mediana de lo medido por las estaciones oficiales de altitud parecida a ±margen de `valida`, con la temperatura reducida a la altitud
    del lugar. Primero las de ≤ RADIO_KM; si no hay ninguna, hasta RADIO_AMPLIO_KM."""
    validas = [o for o in est if o.get("hora") and o.get("temp_c") is not None
               and abs((datetime.fromisoformat(o["hora"].replace("Z", "+00:00")) - valida).total_seconds()) <= margen_min * 60
               and sources.representativa(o.get("alt_m"), alt_ref)]
    cerca = [o for o in validas if (o.get("dist_km") or 0) <= RADIO_KM] or [o for o in validas if (o.get("dist_km") or 0) <= RADIO_AMPLIO_KM]
    if not cerca:
        return None
    return {"temp_c": _mediana([_reducir(o["temp_c"], o.get("alt_m"), alt_ref) for o in cerca]),
            "crudo_c": _mediana([o["temp_c"] for o in cerca]), "n": len(cerca), "alt": _mediana([o.get("alt_m") for o in cerca]),
            "viento_ms": _mediana([o["viento_kmh"] / 3.6 if o.get("viento_kmh") is not None else None for o in cerca]),
            "lluvia_mm": _mediana([o.get("lluvia_1h_mm") for o in cerca])}


async def _oficiales(http, c: tuple, alt: float | None, hacia: datetime | None = None) -> list[dict]:
    """Estaciones oficiales de altitud parecida: METAR, XEMA (Cataluña) y AEMET (España, solo las últimas ~12 h)."""
    from . import aemet_obs
    res = await asyncio.gather(sources.nearby(http, c[0], c[1], RADIO_AMPLIO_KM, alt_ref=alt, hacia=hacia),
                               aemet_obs.cerca(http, c[0], c[1], RADIO_AMPLIO_KM, alt, hacia), return_exceptions=True)
    return [o for r in res if isinstance(r, list) for o in r]


async def _alt_lugar(http, slug: str, c: tuple, guardada: float | None) -> float | None:
    if guardada is not None:
        return guardada
    from . import altitudes
    return (await altitudes.de_puntos(http, [(c[0], c[1])]))[0]


async def _aprs_repr(http, c: tuple, valida: datetime, alt: float | None) -> dict | None:
    from . import altitudes
    try:
        cand = await asyncio.to_thread(_aprs_cerca, c[0], c[1], valida, RADIO_KM, 35)
        alts = {}
        if cand and alt is not None:
            vals = await altitudes.de_puntos(http, [(o.lat, o.lon) for o in cand])
            alts = {altitudes._k(o.lat, o.lon): a for o, a in zip(cand, vals) if a is not None}
        return await asyncio.to_thread(medido_aprs, c[0], c[1], valida, RADIO_KM, 35, alts, alt)
    except Exception as e:  # noqa: BLE001
        log.warning("verif APRS: %s", e)
        return None


def _guardar_oficial(con, slug: str, valida: datetime, m: dict, ahora: datetime, alt: float | None, solo_nuevas: bool) -> int:
    cur = con.execute("UPDATE verif_pred SET obs_c = %s, obs_c_crudo = %s, n_est = %s, verificada = %s, obs_viento = %s, obs_lluvia = %s, "
                      "alt_obs = %s, alt_lugar = coalesce(alt_lugar, %s), metodo_obs = 2 WHERE lugar = %s AND valida = %s"
                      + (" AND obs_c IS NULL" if solo_nuevas else ""),
                      [m["temp_c"], m["crudo_c"], m["n"], ahora, m["viento_ms"], m["lluvia_mm"], m["alt"], alt, slug, valida])
    return cur.rowcount


async def verificar(http: httpx.AsyncClient, ahora: datetime | None = None) -> int:
    """Completa con lo medido las predicciones cuya hora acaba de pasar: estaciones oficiales (XEMA/METAR, por la red) y balizas APRS
    (de la base, sin consultas externas), en ambos casos solo las de altitud parecida a la del lugar. Devuelve las comparaciones hechas."""
    ahora = ahora or datetime.now(timezone.utc); hechas = 0
    try:
        pend = _pendientes(ahora)
        por_lugar: dict[str, list[dict]] = {}
        for r in pend:
            por_lugar.setdefault(r["lugar"], []).append(r)
        for slug, filas in por_lugar.items():
            c = coords(slug)
            if not c:
                continue
            alt = await _alt_lugar(http, slug, c, next((r["alt_lugar"] for r in filas if r.get("alt_lugar") is not None), None))
            est = None
            for r in filas:
                valida = r["valida"]
                if r["falta_oficial"]:
                    if est is None:
                        est = await _oficiales(http, c, alt)
                    m = oficial_representativo(est, valida, alt)
                    if m:
                        with pool().connection() as con:
                            hechas += _guardar_oficial(con, slug, valida, m, ahora, alt, solo_nuevas=True)
                if r["falta_aprs"]:
                    m = await _aprs_repr(http, c, valida, alt)
                    if m:
                        with pool().connection() as con:
                            cur = con.execute("UPDATE verif_pred SET obs_aprs_c = %s, obs_aprs_viento = %s, obs_aprs_lluvia = %s, n_aprs = %s, "
                                              "verificada_aprs = %s, alt_aprs = %s WHERE lugar = %s AND valida = %s AND verificada_aprs IS NULL",
                                              [m["temp_c"], m["viento_ms"], m["lluvia_mm"], m["n"], ahora, m["alt"], slug, valida])
                            hechas += cur.rowcount
        with pool().connection() as con:
            con.execute("DELETE FROM verif_pred WHERE valida < %s", [ahora - timedelta(days=CONSERVAR_DIAS)])
    except Exception as e:  # noqa: BLE001
        log.warning("verif.verificar: %s", e)
    return hechas


async def reverificar(http: httpx.AsyncClient, dias: int = 30, pausa_s: float = 0.5) -> dict:
    """Vuelve a verificar con el método representativo las comparaciones antiguas (metodo_obs NULL): estaciones de altitud parecida y lo
    medido sacado del archivo de XEMA y METAR a la hora exacta. Las que no se pueden recalcular (sin estaciones válidas o fuera del archivo)
    se descartan (metodo_obs = 0, sin medida) para que no contaminen el acierto ni las correcciones. Devuelve un recuento."""
    ahora = datetime.now(timezone.utc)
    hechas = descartadas = 0
    with pool().connection() as con:
        pares = con.execute("SELECT lugar, valida, max(alt_lugar) AS alt_lugar FROM verif_pred WHERE metodo_obs IS NULL AND valida > %s AND valida <= %s "
                            "AND (obs_c IS NOT NULL OR obs_aprs_c IS NOT NULL) GROUP BY lugar, valida ORDER BY lugar, valida",
                            [ahora - timedelta(days=dias), ahora - timedelta(minutes=40)]).fetchall()
    alts: dict[str, float | None] = {}
    for r in pares:
        slug, valida = r["lugar"], r["valida"]
        c = coords(slug)
        if not c:
            continue
        if slug not in alts:
            alts[slug] = await _alt_lugar(http, slug, c, r["alt_lugar"])
        alt = alts[slug]
        try:
            est = await _oficiales(http, c, alt, valida)
            m = oficial_representativo(est, valida, alt)
            ma = await _aprs_repr(http, c, valida, alt)
            with pool().connection() as con:
                if m:
                    hechas += _guardar_oficial(con, slug, valida, m, ahora, alt, solo_nuevas=False)
                else:
                    descartadas += con.execute("UPDATE verif_pred SET obs_c = NULL, obs_c_crudo = NULL, obs_viento = NULL, obs_lluvia = NULL, n_est = NULL, "
                                               "metodo_obs = 0, alt_lugar = coalesce(alt_lugar, %s) WHERE lugar = %s AND valida = %s",
                                               [alt, slug, valida]).rowcount
                con.execute("UPDATE verif_pred SET obs_aprs_c = %s, obs_aprs_viento = %s, obs_aprs_lluvia = %s, n_aprs = %s, alt_aprs = %s, "
                            "verificada_aprs = coalesce(verificada_aprs, %s) WHERE lugar = %s AND valida = %s",
                            [ma and ma["temp_c"], ma and ma["viento_ms"], ma and ma["lluvia_mm"], ma and ma["n"], ma and ma["alt"], ahora, slug, valida])
        except Exception as e:  # noqa: BLE001
            log.warning("verif.reverificar %s %s: %s", slug, valida, e)
        if pausa_s:
            await asyncio.sleep(pausa_s)
    log.info("verif.reverificar: %s comparaciones recalculadas, %s descartadas (%s horas)", hechas, descartadas, len(pares))
    return {"horas": len(pares), "recalculadas": hechas, "descartadas": descartadas}


# ---------- métricas de acierto por modelo, variable y fuente ----------
VENTANAS_METRICAS = {"24h": 1, "7d": 7, "30d": 30}
PARES = {   # variable → fuente → (previsto, medido, unidad)
    "temperatura": {"oficial": ("pred_c", "obs_c", "°C"), "aprs": ("pred_c", "obs_aprs_c", "°C")},
    "viento": {"oficial": ("pred_viento", "obs_viento", "m/s"), "aprs": ("pred_viento", "obs_aprs_viento", "m/s")},
    "lluvia": {"oficial": ("pred_lluvia", "obs_lluvia", "mm/h"), "aprs": ("pred_lluvia", "obs_aprs_lluvia", "mm/h")},
}
LLUVIA_UMBRAL_MM = 0.2


def _sql_metricas() -> tuple[str, list[tuple]]:
    cols, claves = [], []
    for ven, dias in VENTANAS_METRICAS.items():
        for var, fuentes in PARES.items():
            for fu, (p, o, _) in fuentes.items():
                f = f"FILTER (WHERE {o} IS NOT NULL AND {p} IS NOT NULL AND valida > now() - interval '{dias} days')"
                a = f"v{ven}_{var}_{fu}"
                cols += [f"count(*) {f} AS {a}_n", f"avg(abs({p} - {o})) {f} AS {a}_mae", f"avg({p} - {o}) {f} AS {a}_sesgo"]
                if var == "lluvia":
                    cols.append(f"avg((({p} >= {LLUVIA_UMBRAL_MM}) = ({o} >= {LLUVIA_UMBRAL_MM}))::int) {f} AS {a}_acierto")
                claves.append((ven, var, fu, a))
    sql = ("SELECT modelo, " + ", ".join(cols) + " FROM verif_pred WHERE lead_h = %s AND valida > now() - interval '30 days' "
           "AND lugar = ANY(%s) GROUP BY modelo")
    return sql, claves


_cache_metricas: dict[tuple, tuple[float, dict]] = {}


def metricas(lugares: list[str], lead_h: int = 24, min_n: int = 3) -> dict:
    """Como _metricas, con caché de 5 min (la consulta tarda ~0,1 s con 120 días guardados y los datos cambian cada 6 h)."""
    k = (tuple(lugares), lead_h, min_n)
    hit = _cache_metricas.get(k)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    out = _metricas(lugares, lead_h, min_n)
    if len(_cache_metricas) > 200:
        _cache_metricas.clear()
    _cache_metricas[k] = (time.time(), out)
    return out


def _metricas(lugares: list[str], lead_h: int = 24, min_n: int = 3) -> dict:
    """Error medio (MAE) y sesgo (previsto − medido) de cada modelo en temperatura, viento y lluvia, frente a las estaciones oficiales y a las
    balizas APRS, en las últimas 24 h, 7 días y 30 días. En lluvia, además, el % de horas en que acierta si llueve o no (≥ 0,2 mm).
    Una sola consulta (filtra por `valida` y usa el índice verif_pred_valida o verif_pred_lugar). Solo lee la base de datos."""
    sql, claves = _sql_metricas()
    with pool().connection() as con:
        filas = con.execute(sql, [lead_h, lugares]).fetchall()
    ventanas: dict = {v: {var: {fu: [] for fu in PARES[var]} for var in PARES} for v in VENTANAS_METRICAS}
    for f in filas:
        for ven, var, fu, a in claves:
            n = f[f"{a}_n"] or 0
            if n < min_n:
                continue
            x = {"modelo": f["modelo"], "etiqueta": openmeteo.MODEL_LABELS.get(f["modelo"], f["modelo"]), "n": n,
                 "mae": round(f[f"{a}_mae"], 2), "sesgo": round(f[f"{a}_sesgo"], 2)}
            if var == "lluvia":
                x["acierto_lluvia_pct"] = round(100 * f[f"{a}_acierto"])
            ventanas[ven][var][fu].append(x)
    for ven in ventanas.values():
        for var in ven.values():
            for lista in var.values():
                lista.sort(key=lambda x: (x["mae"], -x["n"]))
    try:
        prob = brier(lugares, 30, lead_h)
    except Exception as e:  # noqa: BLE001
        log.warning("verif.brier: %s", e)
        prob = None
    return {"lugares": lugares, "lead_h": lead_h, "minimo_n": min_n, "probabilistica": prob,
            "unidades": {var: next(iter(f.values()))[2] for var, f in PARES.items()},
            "ventanas": ventanas,
            "mejor": {ven: {var: {fu: (lst[0]["etiqueta"] if lst else None) for fu, lst in fus.items()} for var, fus in vs.items()} for ven, vs in ventanas.items()},
            "metodo": (f"Previsión de cada modelo a {lead_h} h vista frente a la mediana de lo medido a ≤ {RADIO_KM} km: estaciones oficiales de altitud parecida (AEMET, XEMA y METAR; "
                       "la lluvia, AEMET y XEMA) y balizas APRS con control de calidad, con la temperatura llevada a la altitud del lugar. MAE = error medio sin signo; sesgo > 0 = el modelo prevé de más. "
                       f"Viento medio a 10 m en m/s; lluvia en mm en la hora (acierto = llueve o no, umbral {LLUVIA_UMBRAL_MM} mm). "
                       f"Mínimo {min_n} comparaciones por modelo y ventana. Las balizas APRS suelen estar a menos altura o más resguardadas: "
                       "su sesgo de viento es esperable.")}


BINS_FIABILIDAD = ((0, 10), (10, 30), (30, 50), (50, 70), (70, 90), (90, 101))


def brier(lugares: list[str], dias: int = 30, lead_h: int | None = None, min_n: int = 10) -> dict | None:
    """Acierto de la probabilidad de lluvia de los conjuntos (≥ 0,2 mm en la hora) frente a lo medido por estaciones oficiales:
    puntuación de Brier (0 = perfecta), la de la climatología del periodo (decir siempre la frecuencia observada), su mejora relativa
    (BSS > 0: aporta información) y la fiabilidad por tramos (cuando dice 70 %, ¿llueve 7 de cada 10 veces?). None con pocos datos."""
    with pool().connection() as con:
        filas = con.execute("SELECT prob_lluvia / 100.0 AS p, (obs_lluvia >= %s)::int AS o FROM verif_pred WHERE modelo = 'conjunto' AND lugar = ANY(%s) "
                            "AND prob_lluvia IS NOT NULL AND obs_lluvia IS NOT NULL AND valida > now() - make_interval(days => %s)"
                            + (" AND lead_h = %s" if lead_h else ""),
                            [LLUVIA_UMBRAL_MM, lugares, dias] + ([lead_h] if lead_h else [])).fetchall()
    n = len(filas)
    if n < min_n:
        return None
    bs = sum((f["p"] - f["o"]) ** 2 for f in filas) / n
    base = sum(f["o"] for f in filas) / n
    clim = base * (1 - base)
    bins = []
    for lo, hi in BINS_FIABILIDAD:
        sub = [f for f in filas if lo <= 100 * f["p"] < hi]
        if sub:
            bins.append({"desde": lo, "hasta": min(hi, 100), "n": len(sub), "prevista_pct": round(100 * statistics.fmean(f["p"] for f in sub)),
                         "observada_pct": round(100 * statistics.fmean(f["o"] for f in sub))})
    return {"n": n, "brier": round(bs, 3), "brier_climatologia": round(clim, 3), "frecuencia_lluvia_pct": round(100 * base, 1),
            "bss": round(1 - bs / clim, 2) if clim > 0 else None, "fiabilidad": bins, "dias": dias,
            "metodo": "Probabilidad de lluvia (≥ 0,2 mm en la hora) de los conjuntos frente a las estaciones oficiales. Brier: 0 es perfecto; "
                      "BSS > 0 = mejor que decir siempre la frecuencia observada del periodo."}


def precision(lugar: str, dias: int = 30, lead_h: int = 24, min_n: int = MIN_N) -> list[dict]:
    """MAE (°C) y sesgo (previsto − medido) de cada modelo en el lugar, de mejor a peor; solo modelos con MIN_N comparaciones."""
    try:
        with pool().connection() as con:
            rows = con.execute("SELECT modelo, count(*) AS n, avg(abs(pred_c - obs_c)) AS mae, avg(pred_c - obs_c) AS sesgo FROM verif_pred "
                               "WHERE lugar = %s AND lead_h = %s AND obs_c IS NOT NULL AND valida > now() - make_interval(days => %s) "
                               "GROUP BY modelo HAVING count(*) >= %s ORDER BY avg(abs(pred_c - obs_c))", [lugar, lead_h, dias, min_n]).fetchall()
    except Exception as e:  # noqa: BLE001
        log.warning("verif.precision: %s", e)
        return []
    return [{"modelo": r["modelo"], "etiqueta": openmeteo.MODEL_LABELS.get(r["modelo"], r["modelo"]), "n": r["n"], "mae_c": round(r["mae"], 2),
             "sesgo_c": round(r["sesgo"], 2)} for r in rows]


MIN_N_PESOS = 24                       # comparaciones por modelo antes de dejar que el historial mueva la media (≈ 6 días a 4 registros/día)


def pesos(lugar: str) -> dict[str, float] | None:
    """Pesos por modelo para la media de temperatura de un lugar principal, o None (media simple).
    Solo con MG_PONDERAR=1 y al menos 3 modelos con MIN_N_PESOS comparaciones a 24 h. Peso = (MAE medio / MAE del modelo)², acotado a 0,5–2,
    para que ningún modelo mande ni desaparezca; el sesgo no se corrige."""
    import os
    if os.environ.get("MG_PONDERAR") != "1":
        return None
    p = [x for x in precision(lugar, 30, 24, MIN_N_PESOS) if x["modelo"] in openmeteo.MODELS]
    if len(p) < 3:
        return None
    media = statistics.fmean(max(x["mae_c"], 0.1) for x in p)
    return {x["modelo"]: round(min(2.0, max(0.5, (media / max(x["mae_c"], 0.1)) ** 2)), 3) for x in p}


# ---------- lugares extra de cada persona ----------
def mis_lugares(sub: str) -> list[dict]:
    with pool().connection() as con:
        filas = con.execute("SELECT e.clave, e.lat, e.lon, e.nombre, (SELECT count(*) FROM verif_pred v WHERE v.lugar = e.clave AND v.obs_c IS NOT NULL) AS comparaciones "
                            "FROM verif_extra_sub s JOIN verif_extra e USING (clave) WHERE s.sub = %s ORDER BY s.creado", [sub]).fetchall()
    return filas


def poner_mis_lugares(sub: str, lugares: list[dict]) -> list[dict]:
    """Sustituye la lista de lugares extra de la persona (máx. MAX_EXTRA_PERSONA). ValueError si se pasa del tope global."""
    nuevos = {}
    for l in lugares[:MAX_EXTRA_PERSONA]:
        la, lo = round(float(l["lat"]), 2), round(float(l["lon"]), 2)
        nuevos[clave_extra(la, lo)] = (la, lo, (l.get("nombre") or "").strip()[:80] or f"{la:.2f}, {lo:.2f}")
    with pool().connection() as con:
        with con.transaction():
            existentes = {r["clave"] for r in con.execute("SELECT clave FROM verif_extra e WHERE EXISTS (SELECT 1 FROM verif_extra_sub s WHERE s.clave = e.clave AND s.sub <> %s)", [sub]).fetchall()}
            total = len(existentes | set(nuevos))
            if total > MAX_EXTRA_TOTAL:
                raise ValueError(f"Ya se verifican {MAX_EXTRA_TOTAL} lugares extra en este servidor (es el tope para no gastar la cuota de Open-Meteo)")
            con.execute("DELETE FROM verif_extra_sub WHERE sub = %s", [sub])
            for k, (la, lo, nom) in nuevos.items():
                con.execute("INSERT INTO verif_extra (clave, lat, lon, nombre) VALUES (%s,%s,%s,%s) ON CONFLICT (clave) DO NOTHING", [k, la, lo, nom])
                con.execute("INSERT INTO verif_extra_sub (sub, clave) VALUES (%s,%s) ON CONFLICT DO NOTHING", [sub, k])
            con.execute("DELETE FROM verif_extra e WHERE NOT EXISTS (SELECT 1 FROM verif_extra_sub s WHERE s.clave = e.clave)")
    extras(refrescar=True)
    return mis_lugares(sub)


def borrar_de(sub: str) -> None:
    with pool().connection() as con:
        con.execute("DELETE FROM verif_extra_sub WHERE sub = %s", [sub])
        con.execute("DELETE FROM verif_extra e WHERE NOT EXISTS (SELECT 1 FROM verif_extra_sub s WHERE s.clave = e.clave)")
    extras(refrescar=True)


_ultimo_tramo: str | None = None


async def registrar_extras(obtener, cuota_estado, ahora: datetime | None = None, espera_s: float = 5) -> int:
    """A las horas de registro, consulta UNA vez cada lugar principal y extra (`obtener(lat, lon)` = resumen forzado, que registra lo previsto).
    Se salta el tramo entero si Open-Meteo va justo de cuota. Devuelve cuántos lugares consultó."""
    global _ultimo_tramo
    ahora = ahora or datetime.now(timezone.utc)
    tramo = ahora.strftime("%Y-%m-%dT%H")
    if ahora.hour not in HORAS_REGISTRO or ahora.minute >= 50 or tramo == _ultimo_tramo:
        return 0
    _ultimo_tramo = tramo
    est = cuota_estado()
    if est.get("frenado") or (est.get("porcentaje") or {}).get("dia", 0) >= CUOTA_MAX_PCT:
        log.warning("verif: se salta el registro de lugares extra (cuota de Open-Meteo al %s %%)", (est.get("porcentaje") or {}).get("dia"))
        return 0
    n = 0
    # también los principales: el ciclo de pregen (cada 2 h desde el arranque) no siempre cae en una hora de registro y quedaban días sin datos
    for e in [{"lat": p.lat, "lon": p.lon, "nombre": p.name} for p in PLACES] + list(extras(refrescar=True).values()):
        try:
            await obtener(e["lat"], e["lon"])
            n += 1
        except Exception as ex:  # noqa: BLE001
            log.warning("verif extra %s: %s", e["nombre"], ex)
        await asyncio.sleep(espera_s)
    return n


# ---------- informe mensual ----------
def _mes(mes: str | None, ahora: datetime) -> tuple[datetime, datetime, str]:
    if mes:
        ini = datetime.strptime(mes, "%Y-%m").replace(tzinfo=timezone.utc)
    else:
        ini = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    fin = (ini + timedelta(days=32)).replace(day=1)
    return ini, fin, ini.strftime("%Y-%m")


def _ranking(con, lugar: str, ini: datetime, fin: datetime, lead_h: int, min_n: int) -> list[dict]:
    filas = con.execute("SELECT modelo, count(*) AS n, avg(abs(pred_c - obs_c)) AS mae, avg(pred_c - obs_c) AS sesgo, "
                        "avg((abs(pred_c - obs_c) <= 2)::int) AS dentro2 FROM verif_pred WHERE lugar = %s AND lead_h = %s AND obs_c IS NOT NULL "
                        "AND valida >= %s AND valida < %s GROUP BY modelo HAVING count(*) >= %s ORDER BY avg(abs(pred_c - obs_c))",
                        [lugar, lead_h, ini, fin, min_n]).fetchall()
    return [{"modelo": r["modelo"], "etiqueta": openmeteo.MODEL_LABELS.get(r["modelo"], r["modelo"]), "n": r["n"], "mae_c": round(r["mae"], 2),
             "sesgo_c": round(r["sesgo"], 2), "acierto_2c_pct": round(100 * r["dentro2"])} for r in filas]


def informe(lugares: list[str], mes: str | None = None, ahora: datetime | None = None, min_n: int = 4) -> dict:
    """Informe del mes (por defecto, el actual hasta hoy): por lugar, ranking de modelos a 24 h y 12 h, el ganador y cómo iba el mes anterior;
    y un resumen global (MAE medio ponderado por comparaciones). Solo lee la base de datos: no gasta ninguna consulta externa."""
    ahora = ahora or datetime.now(timezone.utc)
    ini, fin, etiqueta = _mes(mes, ahora)
    ini_prev = (ini - timedelta(days=1)).replace(day=1)
    out, glob = [], {}
    with pool().connection() as con:
        for lugar in lugares:
            c = coords(lugar)
            if not c:
                continue
            r24, r12 = _ranking(con, lugar, ini, fin, 24, min_n), _ranking(con, lugar, ini, fin, 12, min_n)
            prev = {x["modelo"]: x for x in _ranking(con, lugar, ini_prev, ini, 24, min_n)}
            dias = con.execute("SELECT count(DISTINCT date(valida)) AS d FROM verif_pred WHERE lugar = %s AND obs_c IS NOT NULL AND valida >= %s AND valida < %s",
                               [lugar, ini, fin]).fetchone()["d"]
            for x in r24:
                x["mae_mes_anterior_c"] = prev[x["modelo"]]["mae_c"] if x["modelo"] in prev else None
                g = glob.setdefault(x["modelo"], [0, 0.0, x["etiqueta"], 0])
                g[0] += x["n"]; g[1] += x["mae_c"] * x["n"]; g[3] += 1
            out.append({"lugar": lugar, "nombre": c[2], "lat": c[0], "lon": c[1], "principal": not lugar.startswith("x:"), "dias_con_datos": dias,
                        "a_24h": r24, "a_12h": r12, "ganador": r24[0]["etiqueta"] if r24 else None,
                        "nota": None if r24 else f"Aún no hay {min_n} comparaciones por modelo este mes (hacen falta estaciones oficiales de altitud parecida a ≤ {RADIO_AMPLIO_KM} km)."})
    general = sorted(({"modelo": m, "etiqueta": g[2], "n": g[0], "mae_c": round(g[1] / g[0], 2), "lugares": g[3]} for m, g in glob.items()), key=lambda x: x["mae_c"])
    return {"mes": etiqueta, "desde": ini.date().isoformat(), "hasta": min(fin, ahora).date().isoformat(), "lugares": out, "general": general,
            "ganador_general": general[0]["etiqueta"] if general else None,
            "metodo": f"Temperatura prevista por cada modelo a 12 y 24 h, comparada con la mediana de las estaciones oficiales de altitud parecida (AEMET, XEMA y METAR) a ≤ {RADIO_KM} km, llevada a la altitud del lugar. "
                      f"MAE = error medio sin signo; sesgo > 0 = el modelo se pasa de caliente. Mínimo {min_n} comparaciones por modelo."}


# ---------- fiabilidad: cuánto acierta aquí la previsión que se enseña ----------
def lugar_verificado(lat: float, lon: float, max_km: float = 60) -> tuple[str, str, float] | None:
    """(clave, nombre, km) del lugar verificado que representa el punto: un lugar extra a ≤ 5 km o el principal más cercano a ≤ max_km."""
    ext = sorted((sources.haversine(lat, lon, e["lat"], e["lon"]), k, e["nombre"]) for k, e in extras().items())
    if ext and ext[0][0] <= 5:
        return ext[0][1], ext[0][2], round(ext[0][0], 1)
    if not PLACES:
        return None
    p = min(PLACES, key=lambda x: sources.haversine(lat, lon, x.lat, x.lon))
    d = sources.haversine(lat, lon, p.lat, p.lon)
    return (p.slug, p.name, round(d, 1)) if d <= max_km else None


def _de(lista: list[dict], modelo: str) -> dict | None:
    return next((x for x in lista if x["modelo"] == modelo), None)


def fiabilidad(lugar: str, lead_h: int = 24) -> dict | None:
    """Cuánto acierta la previsión de Guilda (la que se enseña) en un lugar verificado, en los últimos 30 días a `lead_h` h vista, frente a
    estaciones oficiales: error típico de temperatura (°C) y viento (km/h), % de horas en que acierta si llueve o no, comparación con la
    media simple de los modelos, el mejor modelo de cada variable y la puntuación de la probabilidad de lluvia. None sin datos."""
    m = metricas([lugar], lead_h, 8)
    v = m["ventanas"]["30d"]
    out: dict = {"lead_h": lead_h, "dias": 30}
    t, w, ll = (v[x]["oficial"] for x in ("temperatura", "viento", "lluvia"))
    if (g := _de(t, "guilda")):
        med = _de(t, "media")
        out["temperatura"] = {"error_temp_c": round(g["mae"], 1), "sesgo_temp_c": round(g["sesgo"], 1), "n": g["n"],
                              "mejora_vs_media_temp_c": round(med["mae"] - g["mae"], 2) if med else None}
    if (g := _de(w, "guilda")):
        med = _de(w, "media")
        out["viento"] = {"error_viento_kmh": round(g["mae"] * 3.6), "n": g["n"],
                         "mejora_vs_media_viento_kmh": round((med["mae"] - g["mae"]) * 3.6, 1) if med else None}
    if (g := _de(ll, "guilda")):
        med = _de(ll, "media")
        out["lluvia"] = {"acierto_lluvia_pct": g.get("acierto_lluvia_pct"), "n": g["n"],
                         "acierto_media_simple_pct": med.get("acierto_lluvia_pct") if med else None}
    reales = {var: [x for x in v[var]["oficial"] if x["modelo"] in openmeteo.MODELS] for var in ("temperatura", "viento", "lluvia")}
    out["mejor_modelo"] = {var: (sorted(xs, key=lambda x: -(x.get("acierto_lluvia_pct") or 0))[0]["etiqueta"] if var == "lluvia" else xs[0]["etiqueta"])
                           for var, xs in reales.items() if xs}
    p = m.get("probabilistica")
    if p:
        out["probabilidad_lluvia"] = {k: p.get(k) for k in ("bss", "brier", "n") if k in p}
    if not any(k in out for k in ("temperatura", "viento", "lluvia")):
        return None
    return out


def frase_fiabilidad(f: dict | None) -> str | None:
    """«Aquí, a 24 h, la temperatura suele fallar ±1,2 °C, el viento ±6 km/h y acierta si llueve o no el 88 % de las horas»."""
    if not f:
        return None
    partes = []
    if f.get("temperatura"):
        partes.append(f"la temperatura suele fallar ±{f['temperatura']['error_temp_c']:.1f} °C".replace(".", ","))
    if f.get("viento"):
        partes.append(f"el viento ±{f['viento']['error_viento_kmh']} km/h")
    if (f.get("lluvia") or {}).get("acierto_lluvia_pct") is not None:
        partes.append(f"acierta si llueve o no el {f['lluvia']['acierto_lluvia_pct']} % de las horas")
    if not partes:
        return None
    t = ", ".join(partes[:-1]) + (" y " if len(partes) > 1 else "") + partes[-1]
    return f"Aquí, a {f['lead_h']} h vista, {t} (últimos {f['dias']} días)."
