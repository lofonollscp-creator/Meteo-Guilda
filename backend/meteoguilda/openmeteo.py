"""Cliente Open-Meteo multi-modelo: resúmenes por tramos, consenso horario, perfil de elevación."""
from __future__ import annotations

import logging
import math
import statistics
from datetime import datetime, timedelta, timezone

import httpx

URL = "https://api.open-meteo.com/v1/forecast"
ELEV_URL = "https://api.open-meteo.com/v1/elevation"
log = logging.getLogger("meteoguilda.openmeteo")
# Previsión puntual: hasta 13 modelos de centros distintos (según la zona) (más modelos = mejor contraste y confianza). Rutas y portátil usan CORE_MODELS
# (decenas de puntos por petición: se limita para respetar la cuota gratuita de Open-Meteo).
CORE_MODELS = ["ecmwf_ifs025", "icon_seamless", "gfs_seamless", "meteofrance_seamless"]
# ecmwf_ifs (HRES 9 km) va antes que los regionales: fuera de su zona KNMI y DMI devuelven una copia exacta de él y quitar_duplicados se queda
# con el original. metno_seamless ya no se pide: en toda la península era ECMWF IFS con otro nombre (contaba doble en la media).
MODELS = CORE_MODELS + ["ecmwf_ifs", "ecmwf_aifs025_single", "ncep_aigfs025", "gem_seamless", "ukmo_seamless",
                        # regionales de alta resolución (HARMONIE-AROME en el NE peninsular; fuera dan «sin datos» o una copia de ECMWF, que se quita)
                        "knmi_seamless", "dmi_seamless", "meteoswiss_icon_seamless", "italia_meteo_arpae_icon_2i",
                        # globales de otros centros (más independencia entre modelos = mejor consenso)
                        "jma_seamless", "cma_grapes_global"]
# Modelos que son el mismo modelo a otra resolución: en la media cuentan como uno (su peso se reparte)
FAMILIAS = {"ecmwf_ifs025": "ecmwf_ifs", "ecmwf_ifs": "ecmwf_ifs"}
MODEL_LABELS = {"ecmwf_ifs025": "ECMWF IFS", "ecmwf_aifs025_single": "ECMWF AIFS (IA)", "icon_seamless": "DWD ICON",
                "gfs_seamless": "NOAA GFS", "meteofrance_seamless": "Météo-France (AROME/ARPEGE)", "gem_seamless": "ECCC GEM (Canadá)",
                "ukmo_seamless": "UK Met Office", "knmi_seamless": "KNMI HARMONIE", "dmi_seamless": "DMI HARMONIE (Dinamarca)",
                "metno_seamless": "MET Noruega", "meteoswiss_icon_seamless": "MeteoSwiss ICON", "italia_meteo_arpae_icon_2i": "ARPAE ICON 2I (Italia)",
                "jma_seamless": "JMA (Japón)", "ecmwf_ifs": "ECMWF IFS HRES 9 km", "ncep_aigfs025": "NOAA AIGFS (IA)",
                "cma_grapes_global": "CMA GRAPES (China)",
                # no son modelos: la previsión de Guilda (modelos corregidos y ponderados, ver postproceso.py) y la media simple, que se verifican igual
                "guilda": "Guilda (combinada y corregida)", "media": "Media simple de los modelos",
                "conjunto": "Conjuntos ECMWF·ICON·GEFS (mediana)"}
# Variables de las que se guarda el valor de cada modelo (para el gráfico de contraste)
DETAIL_VARS = ("temperature_2m", "precipitation", "wind_speed_10m", "wind_gusts_10m", "cloud_cover")
VARS = ["temperature_2m", "precipitation", "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m",
        "cloud_cover", "relative_humidity_2m", "surface_pressure", "snowfall", "cape", "freezing_level_height"]
# Dispersión (máx-mín entre modelos) a partir de la cual baja la confianza: (alta, media)
SPREAD = {"temperature_2m": (2.0, 5.0), "precipitation": (1.0, 3.0), "wind_speed_10m": (2.0, 5.0),
          "wind_gusts_10m": (3.0, 8.0), "cloud_cover": (25, 50), "surface_pressure": (2, 5)}
CONF_VARS = tuple(SPREAD)
SUM_VARS = {"precipitation", "snowfall"}
MAX_VARS = {"wind_gusts_10m", "cape"}


def _params(lat, lon, days: int, models: list[str] = MODELS, extra: str = "") -> dict:
    return {"latitude": lat, "longitude": lon, "hourly": ",".join(VARS) + extra,
            "models": ",".join(models), "wind_speed_unit": "ms", "forecast_days": days, "timezone": "auto"}


def quitar_duplicados(raw: dict, vars_: tuple[str, ...] = ("temperature_2m", "wind_speed_10m")) -> dict:
    """Quita las columnas de los modelos que son copia exacta de otro (Open-Meteo rellena los regionales con ECMWF fuera de su zona):
    contarían dos veces en la media. Se queda el primero según MODELS y anota en raw["duplicados"] {copia: original}. Solo series que
    varían (una serie constante no prueba nada) y con al menos 24 valores en común."""
    h = raw.get("hourly") or {}
    nombres = [m for m, _ in _named_cols(h, vars_[0]) if m in MODELS]
    nombres.sort(key=MODELS.index)
    dup: dict[str, str] = {}

    def serie(m: str) -> list:
        return [x for v in vars_ for x in (h.get(f"{v}_{m}") or [])]

    for i, a in enumerate(nombres):
        if a in dup:
            continue
        sa = serie(a)
        if len({x for x in h.get(f"{vars_[0]}_{a}") or [] if x is not None}) < 3:
            continue
        for b in nombres[i + 1:]:
            if b in dup:
                continue
            pares = [(x, y) for x, y in zip(sa, serie(b)) if x is not None and y is not None]
            if len(pares) >= 24 and all(abs(x - y) < 0.05 for x, y in pares):
                dup[b] = a
    if not dup:
        return raw
    out = {**raw, "hourly": {k: v for k, v in h.items() if not any(k.endswith("_" + m) for m in dup)}, "duplicados": dup}
    return out


async def fetch(lat: float, lon: float, days: int = 5, client: httpx.AsyncClient | None = None) -> dict:
    own = client is None
    client = client or httpx.AsyncClient(timeout=30)
    try:
        r = await client.get(URL, params=_params(lat, lon, days))
        r.raise_for_status()
        return quitar_duplicados(r.json())
    finally:
        if own:
            await client.aclose()


async def fetch_many(points: list[tuple[float, float]], days: int = 3,
                     client: httpx.AsyncClient | None = None) -> list[dict]:
    """Una sola petición para varios puntos [(lat, lon), ...]. Devuelve una lista (una por punto)."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=40)
    try:
        r = await client.get(URL, params=_params(",".join(f"{p[0]:.4f}" for p in points),
                                                 ",".join(f"{p[1]:.4f}" for p in points), days, CORE_MODELS))
        r.raise_for_status()
        d = r.json()
        return d if isinstance(d, list) else [d]
    finally:
        if own:
            await client.aclose()


async def elevations(points: list[tuple[float, float]], client: httpx.AsyncClient) -> list[float]:
    """Elevación DEM (m) de N puntos: primero de los mosaicos abiertos de AWS (dem.py, sin cuota); solo si fallan, de Open-Meteo
    (lotes de 100), que gasta la misma cuota diaria que las previsiones."""
    from . import dem
    try:
        return await dem.elevaciones(points, client)
    except dem.DEMNoDisponible as e:
        log.warning("elevación: %s; se usa Open-Meteo", e)
    out: list[float] = []
    for i in range(0, len(points), 100):
        chunk = points[i:i + 100]
        r = await client.get(ELEV_URL, params={"latitude": ",".join(f"{p[0]:.5f}" for p in chunk),
                                               "longitude": ",".join(f"{p[1]:.5f}" for p in chunk)})
        r.raise_for_status()
        out += r.json()["elevation"]
    return out


# ---------- utilidades de series ----------
def _start_index(data: dict, now: datetime | None = None) -> int:
    """Índice de la primera hora >= ahora (hora local del punto). La API devuelve desde las 00:00."""
    times = data["hourly"]["time"]
    now = now or datetime.now(timezone.utc)
    local = (now + timedelta(seconds=data.get("utc_offset_seconds", 0))).replace(tzinfo=None)
    cur = local.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
    for i, t in enumerate(times):
        if t >= cur:
            return i
    return 0


def _named_cols(h: dict, var: str) -> list[tuple[str, list]]:
    """[(modelo, serie)] de una variable; sin sufijo (una sola respuesta) el modelo es 'best_match'."""
    return [(k[len(var) + 1:] if k != var else "best_match", v) for k, v in h.items()
            if k == var or k.startswith(var + "_") and k[len(var) + 1:] in _MODEL_SUFFIX]


def _cols(h: dict, var: str) -> list[list]:
    return [v for _, v in _named_cols(h, var)]


_MODEL_SUFFIX = set(MODELS) | {"best_match"}


def circ_mean(deg: list[float]) -> float:
    s = sum(math.sin(math.radians(d)) for d in deg)
    c = sum(math.cos(math.radians(d)) for d in deg)
    return round(math.degrees(math.atan2(s, c)) % 360)


def _confidence(var: str, spread: float, n_models: int) -> str:
    if n_models < 2:
        return "baja"
    lo, hi = SPREAD.get(var, (2, 5))
    return "alta" if spread <= lo else "media" if spread <= hi else "baja"


def hourly_consensus(data: dict, now: datetime | None = None) -> dict:
    """Media entre modelos hora a hora desde ahora: {'time': [...], var: [valor|None]}."""
    k0 = _start_index(data, now)
    h = data["hourly"]
    out: dict = {"time": h["time"][k0:], "utc_offset": data.get("utc_offset_seconds", 0),
                 "elevation": data.get("elevation")}
    for var in VARS:
        cols = [c[k0:] for c in _cols(h, var)]
        vals = []
        for i in range(len(out["time"])):
            xs = [c[i] for c in cols if i < len(c) and c[i] is not None]
            if not xs:
                vals.append(None)
            elif var == "wind_direction_10m":
                vals.append(circ_mean(xs))
            else:
                vals.append(statistics.fmean(xs))
        out[var] = vals
    return out


# variable de Open-Meteo → clave de pesos por variable (postproceso.pesos_variables)
VAR_PESOS = {"wind_speed_10m": "viento", "wind_gusts_10m": "viento", "precipitation": "lluvia"}


def _pesos_de(var: str, nombres: list[str], pesos: dict[str, float] | None, pesos_var: dict[str, dict[str, float]] | None) -> list[float] | None:
    """Peso de cada modelo en la media de `var`: el aprendido (temperatura: `pesos`; viento y lluvia: `pesos_var`) × el reparto entre los
    modelos de una misma familia. None si todos pesan igual (media simple)."""
    base = pesos if var == "temperature_2m" else (pesos_var or {}).get(VAR_PESOS.get(var, ""))
    fam = [FAMILIAS.get(m, m) for m in nombres]
    w = [(base or {}).get(m, 1.0) / fam.count(f) for m, f in zip(nombres, fam)]
    return None if len(set(w)) <= 1 else w


def summarize(data: dict, step_h: int = 3, max_steps: int = 40, now: datetime | None = None, pesos: dict[str, float] | None = None,
              pesos_var: dict[str, dict[str, float]] | None = None) -> dict:
    """Tramos de `step_h` h desde ahora: media entre modelos, rango y confianza.
    `pesos` (modelo → peso, opcional): la media de la TEMPERATURA pasa a ser ponderada por el acierto histórico local (ver verif.pesos);
    `pesos_var` ({"viento"|"lluvia": {modelo: peso}}) hace lo mismo con viento, rachas y lluvia. Los modelos de una misma familia
    (FAMILIAS) se reparten un solo voto. Sin pesos ni familias repetidas, media simple."""
    k0 = _start_index(data, now)
    h = {k: v[k0:] for k, v in data["hourly"].items()}
    times = h["time"]
    named = {var: _named_cols(h, var) for var in VARS}
    series = {var: [c for _, c in cols] for var, cols in named.items()}
    steps = []
    detail: dict[str, dict[str, list]] = {v: {m: [] for m, _ in named[v]} for v in DETAIL_VARS if v in named}
    for i in range(0, min(len(times), step_h * max_steps), step_h):
        row: dict = {"time": times[i]}
        confs = []
        for var, cols in series.items():
            per_model = []
            nombres = []
            for (m, _), c in zip(named[var], cols):
                chunk = [x for x in c[i:i + step_h] if x is not None]
                if chunk:
                    per_model.append(chunk)
                    nombres.append(m)
            if not per_model:
                continue
            if var == "wind_direction_10m":
                row[var] = {"mean": circ_mean([statistics.fmean(c) for c in per_model])}
                continue
            if var in SUM_VARS:
                vals = [sum(c) for c in per_model]
            elif var in MAX_VARS:
                vals = [max(c) for c in per_model]
            else:
                vals = [statistics.fmean(c) for c in per_model]
            spread = max(vals) - min(vals)
            row[var] = {"mean": round(statistics.fmean(vals), 1), "min": round(min(vals), 1),
                        "max": round(max(vals), 1)}
            w = _pesos_de(var, nombres, pesos, pesos_var)
            if w:
                row[var]["mean"] = round(sum(v * x for v, x in zip(vals, w)) / sum(w), 1)
                row[var]["ponderada"] = True
            if var in CONF_VARS:
                confs.append(_confidence(var, spread, len(vals)))
        for var, per in detail.items():
            for m, c in named[var]:
                chunk = [x for x in c[i:i + step_h] if x is not None]
                per[m].append(None if not chunk else round(sum(chunk) if var in SUM_VARS else max(chunk) if var in MAX_VARS else statistics.fmean(chunk), 1))
        row["confidence"] = ("baja" if "baja" in confs else "media" if "media" in confs else "alta") if confs else "baja"
        steps.append(row)
    # solo los modelos que respondieron con datos en esa variable (los regionales no cubren todo el planeta)
    detail = {v: {m: s for m, s in per.items() if any(x is not None for x in s)} for v, per in detail.items()}
    used = sorted({m for per in detail.values() for m in per if m in MODELS}, key=MODELS.index)
    out = {"lat": data.get("latitude"), "lon": data.get("longitude"), "elevation_m": data.get("elevation"),
           "models": used or CORE_MODELS, "por_modelo": detail, "steps": steps, "utc_offset_s": data.get("utc_offset_seconds", 0)}
    if data.get("duplicados"):
        out["duplicados"] = data["duplicados"]
    return out


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s)
