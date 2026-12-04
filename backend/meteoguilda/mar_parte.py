"""Parte de mar y playa por actividad: baño, kayak, paddle surf, vela ligera, surf o pesca desde costa.

Junta el oleaje de Open-Meteo Marine (mar.py: ola, periodo, mar de fondo, agua y nivel del mar) con el viento de la media de modelos
(main.get_summary) y da, hora a hora durante 48 h: nivel (0 bien, 1 precaución, 2 desaconsejado) con sus motivos, una bandera orientativa
de baño, si sopla TERRAL (viento de tierra hacia el mar, el que aleja kayaks y tablas de la orilla) y las mejores franjas de día.

La orientación de la costa (hacia dónde queda el mar abierto) se estima sola: se mira en qué puntos de un anillo de ~4 km hay datos de oleaje
y se promedia su rumbo; se guarda en memoria. Las mareas salen del nivel del mar del mismo modelo (pleamar y bajamar; en el Mediterráneo
apenas se notan y se dice). Todo orientativo y por reglas: no sustituye a la bandera del socorrista ni al parte de Salvamento Marítimo."""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from . import mar as mar_mod

router = APIRouter()
ANILLO_KM = 4.0
TERRAL_ANGULO = 60                       # ± grados alrededor de «de tierra a mar» para llamarlo terral
_orientaciones: dict[tuple, float | None] = {}

# ola_max/racha_max/viento_max: por encima, desaconsejado; *_prec: por encima, precaución. terral_max: km/h de terral que ya es peligroso.
ACTIVIDADES = {
    "baño": {"label": "Baño", "icono": "figure.pool.swim", "ola_prec": 0.6, "ola_max": 1.2, "racha_prec": 35, "racha_max": 50, "terral_max": 20, "agua_min": 18},
    "kayak": {"label": "Kayak", "icono": "figure.water.fitness", "ola_prec": 0.5, "ola_max": 1.0, "viento_prec": 15, "viento_max": 22, "racha_max": 35, "terral_max": 12},
    "paddle": {"label": "Paddle surf", "icono": "figure.surfing", "ola_prec": 0.3, "ola_max": 0.6, "viento_prec": 10, "viento_max": 16, "racha_max": 28, "terral_max": 8},
    "vela": {"label": "Vela ligera", "icono": "sailboat", "ola_prec": 1.0, "ola_max": 1.8, "viento_min": 8, "viento_prec": 30, "viento_max": 40, "racha_max": 50, "terral_max": 30},
    "surf": {"label": "Surf", "icono": "water.waves", "ola_min": 0.7, "periodo_min": 7, "ola_prec": 2.5, "ola_max": 3.5, "viento_prec": 20, "viento_max": 30, "racha_max": 45},
    "pesca": {"label": "Pesca desde costa", "icono": "fish", "ola_prec": 1.5, "ola_max": 2.5, "racha_prec": 40, "racha_max": 60},
}
HORAS_DIA = (7, 21)


# ---------- geometría (pura) ----------
def _destino(lat: float, lon: float, rumbo: float, km: float) -> tuple[float, float]:
    d = km / 6371.0
    la1, lo1, b = map(math.radians, (lat, lon, rumbo))
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(b))
    lo2 = lo1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(la1), math.cos(d) - math.sin(la1) * math.sin(la2))
    return round(math.degrees(la2), 4), round(math.degrees(lo2), 4)


def media_rumbos(rumbos: list[float]) -> float | None:
    if not rumbos:
        return None
    x = sum(math.cos(math.radians(r)) for r in rumbos)
    y = sum(math.sin(math.radians(r)) for r in rumbos)
    if math.hypot(x, y) < 0.3 * len(rumbos):          # mar por todas partes (isla pequeña, mar abierto) o sin dirección clara
        return None
    return round(math.degrees(math.atan2(y, x)) % 360)


def dif_angulo(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def es_terral(viento_desde: float | None, mar_hacia: float | None) -> bool:
    """El viento viene de tierra: sopla desde el lado contrario al mar."""
    if viento_desde is None or mar_hacia is None:
        return False
    return dif_angulo(viento_desde, (mar_hacia + 180) % 360) <= TERRAL_ANGULO


def rumbo_texto(g: float | None) -> str | None:
    return None if g is None else ["N", "NE", "E", "SE", "S", "SO", "O", "NO"][int(((g % 360) + 22.5) // 45) % 8]


async def orientacion(http: httpx.AsyncClient, lat: float, lon: float) -> float | None:
    """Rumbo hacia el mar abierto desde el punto (0 = N, 90 = E…), o None si no se puede saber. Una consulta por punto (~1 km), en memoria."""
    k = (round(lat, 2), round(lon, 2))
    if k in _orientaciones:
        return _orientaciones[k]
    rumbos = list(range(0, 360, 30))
    pts = [_destino(lat, lon, r, ANILLO_KM) for r in rumbos]
    try:
        r = await http.get(mar_mod.URL, params={"latitude": ",".join(str(p[0]) for p in pts), "longitude": ",".join(str(p[1]) for p in pts),
                                                "hourly": "wave_height", "forecast_days": 1})
        r.raise_for_status()
        datos = r.json()
    except (httpx.HTTPError, ValueError):
        return None                                   # no se guarda: se reintenta la próxima vez
    datos = datos if isinstance(datos, list) else [datos]
    con_mar = [rb for rb, d in zip(rumbos, datos) if any(v is not None for v in ((d or {}).get("hourly") or {}).get("wave_height") or [])]
    o = media_rumbos(con_mar) if 0 < len(con_mar) < len(rumbos) else None
    _orientaciones[k] = o
    if len(_orientaciones) > 2000:
        _orientaciones.pop(next(iter(_orientaciones)))
    return o


# ---------- evaluación (pura) ----------
def _paso_de(summary: dict, hora: str) -> dict | None:
    """El tramo de 3 h del resumen que contiene esa hora local («YYYY-MM-DDTHH:MM»)."""
    t = datetime.fromisoformat(hora)
    for s in summary.get("steps") or []:
        ini = datetime.fromisoformat(s["time"])
        if ini <= t < ini + timedelta(hours=3):
            return s
    return None


def _v(step: dict | None, var: str, k: str = "mean"):
    x = (step or {}).get(var)
    return x.get(k) if isinstance(x, dict) else None


def evaluar_hora(h: dict, step: dict | None, act: dict, mar_hacia: float | None) -> dict:
    ola, periodo, agua = h.get("ola_m"), h.get("periodo_s"), h.get("agua_c")
    w, g = _v(step, "wind_speed_10m"), _v(step, "wind_gusts_10m", "max")
    viento = round(w * 3.6) if w is not None else None
    racha = round(g * 3.6) if g is not None else None
    vdir = _v(step, "wind_direction_10m")
    terral = es_terral(vdir, mar_hacia) and (viento or 0) >= 5
    tormenta = (_v(step, "cape", "max") or 0) >= 800 and (_v(step, "precipitation") or 0) >= 0.5
    nivel, motivos = 0, []

    def peor(n: int, m: str):
        nonlocal nivel
        nivel = max(nivel, n)
        motivos.append(m)
    if ola is not None:
        if act.get("ola_max") is not None and ola > act["ola_max"]:
            peor(2, f"olas de {ola:.1f} m")
        elif act.get("ola_prec") is not None and ola > act["ola_prec"]:
            peor(1, f"olas de {ola:.1f} m")
        if act.get("ola_min") is not None and ola < act["ola_min"]:
            peor(2, f"poca ola ({ola:.1f} m)")
    if act.get("periodo_min") is not None and periodo is not None and periodo < act["periodo_min"]:
        peor(1, f"periodo corto ({periodo:.0f} s)")
    if viento is not None:
        if act.get("viento_max") is not None and viento > act["viento_max"]:
            peor(2, f"viento de {viento} km/h")
        elif act.get("viento_prec") is not None and viento > act["viento_prec"]:
            peor(1, f"viento de {viento} km/h")
        if act.get("viento_min") is not None and viento < act["viento_min"]:
            peor(1, f"poco viento ({viento} km/h)")
    if racha is not None:
        if act.get("racha_max") is not None and racha > act["racha_max"]:
            peor(2, f"rachas de {racha} km/h")
        elif act.get("racha_prec") is not None and racha > act["racha_prec"]:
            peor(1, f"rachas de {racha} km/h")
    if terral and act.get("terral_max") is not None:
        peor(2 if (viento or 0) >= act["terral_max"] else 1, f"terral de {viento} km/h (te aleja de la orilla)")
    if tormenta:
        peor(2, "riesgo de tormenta")
    if act.get("agua_min") is not None and agua is not None and agua < act["agua_min"]:
        peor(1, f"agua fría ({agua:.0f} °C)")
    return {"hora": h["hora"], "ola_m": ola, "periodo_s": periodo, "fondo_m": h.get("fondo_m"), "agua_c": agua, "estado": h.get("estado"),
            "viento_kmh": viento, "racha_kmh": racha, "viento_dir": rumbo_texto(vdir), "terral": terral, "tormenta": tormenta,
            "nivel": nivel, "motivos": motivos, "bandera": bandera(ola, racha, viento if terral else 0, tormenta)}


def bandera(ola: float | None, racha: int | None, terral_kmh: int | None, tormenta: bool) -> str:
    """Bandera orientativa de baño (la que manda es la del socorrista)."""
    if tormenta or (ola or 0) >= 1.5 or (racha or 0) >= 55:
        return "roja"
    if (ola or 0) >= 0.7 or (racha or 0) >= 38 or (terral_kmh or 0) >= 15:
        return "amarilla"
    return "verde"


def mareas(horas: list[dict]) -> dict | None:
    """Pleamares y bajamares (extremos locales del nivel del mar) y la carrera; None si no hay datos."""
    serie = [(h["hora"], h["nivel_m"]) for h in horas if h.get("nivel_m") is not None]
    if len(serie) < 6:
        return None
    ev = []
    for i in range(1, len(serie) - 1):
        a, b, c = serie[i - 1][1], serie[i][1], serie[i + 1][1]
        if b > a and b >= c:
            ev.append({"hora": serie[i][0], "tipo": "pleamar", "nivel_m": round(b, 2)})
        elif b < a and b <= c:
            ev.append({"hora": serie[i][0], "tipo": "bajamar", "nivel_m": round(b, 2)})
    niveles = [v for _, v in serie]
    carrera = round(max(niveles) - min(niveles), 2)
    return {"eventos": ev[:8], "carrera_m": carrera,
            "nota": "Mareas inapreciables (como en casi todo el Mediterráneo): cambios de pocos centímetros." if carrera < 0.3 else
                    "Nivel del mar del modelo (marea y efecto del viento y la presión). Para navegar, usa el anuario de mareas oficial."}


def ventanas(evaluadas: list[dict], min_h: int = 2) -> list[dict]:
    out, run = [], []
    for h in evaluadas + [None]:
        ok = h is not None and h["nivel"] == 0 and HORAS_DIA[0] <= int(h["hora"][11:13]) < HORAS_DIA[1]
        if ok and run and datetime.fromisoformat(h["hora"]) - datetime.fromisoformat(run[-1]["hora"]) > timedelta(hours=1):
            out.append(run)
            run = []
        if ok:
            run.append(h)
        elif run:
            out.append(run)
            run = []
    res = []
    for r in out:
        if len(r) < min_h:
            continue
        olas = [x["ola_m"] for x in r if x["ola_m"] is not None]
        rachas = [x["racha_kmh"] for x in r if x["racha_kmh"] is not None]
        res.append({"desde": r[0]["hora"], "hasta": (datetime.fromisoformat(r[-1]["hora"]) + timedelta(hours=1)).isoformat(timespec="minutes"),
                    "horas": len(r), "ola_m": [min(olas), max(olas)] if olas else None, "racha_max_kmh": max(rachas) if rachas else None,
                    "bandera": max((x["bandera"] for x in r), key=["verde", "amarilla", "roja"].index)})
    return res


def construir(marine: dict, summary: dict | None, actividad: str, mar_hacia: float | None) -> dict:
    act = ACTIVIDADES[actividad]
    if not marine.get("hay_mar"):
        return {"hay_mar": False, "actividad": actividad, "nombre": act["label"], "nota": marine.get("nota")}
    ev = [evaluar_hora(h, _paso_de(summary or {}, h["hora"]), act, mar_hacia) for h in marine["horas"]]
    v = ventanas(ev)
    ahora = ev[0] if ev else None
    agua = [h["agua_c"] for h in ev if h["agua_c"] is not None]
    return {"hay_mar": True, "actividad": actividad, "nombre": act["label"], "icono": act["icono"],
            "orientacion": {"mar_hacia": mar_hacia, "texto": f"el mar queda al {rumbo_texto(mar_hacia)}" if mar_hacia is not None else None},
            "ahora": ahora, "bandera_ahora": ahora["bandera"] if ahora else None, "agua_c": agua[0] if agua else None,
            "ventanas": v, "horas": ev, "mareas": mareas(marine["horas"]), "frase": frase(act, ahora, v),
            "desactualizado": marine.get("desactualizado", False),
            "nota": "Orientativo, con modelos de ~5-25 km: en calas y puertos el mar real puede ser distinto. Manda la bandera del socorrista "
                    "y el parte de Salvamento Marítimo (AEMET). El terral se calcula con la orientación estimada de la costa."}


def frase(act: dict, ahora: dict | None, v: list[dict]) -> str:
    partes = []
    if ahora:
        estado = ["bien", "con precaución", "desaconsejado"][ahora["nivel"]]
        partes.append(f"{act['label']} ahora: {estado}" + (f" ({', '.join(ahora['motivos'][:2])})" if ahora["motivos"] else "") + ".")
    if v:
        w = v[0]
        partes.append(f"Mejor franja: {w['desde'][8:10]}/{w['desde'][5:7]} de {w['desde'][11:16]} a {w['hasta'][11:16]}.")
    else:
        partes.append("Ninguna franja buena de día en las próximas 48 h.")
    return " ".join(partes)


# ---------- API ----------
@router.get("/api/mar/actividades")
def actividades():
    """Actividades del parte de mar con sus umbrales (ola, viento, rachas, terral, agua)."""
    return {"actividades": [{"id": k, **v} for k, v in ACTIVIDADES.items()]}


@router.get("/api/mar/parte")
async def parte(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), actividad: str = "baño",
                orientacion_mar: float | None = Query(None, ge=0, lt=360)):
    """Parte de mar para una actividad (baño, kayak, paddle, vela, surf, pesca) en 48 h: nivel y motivos por hora, bandera orientativa,
    terral, agua, mareas y las mejores franjas de día. `orientacion_mar` (grados hacia el mar abierto) si la sabes; si no, se estima."""
    from .main import get_summary, limit
    limit(request, "point")
    actividad = actividad.strip().lower().replace("bano", "baño")
    if actividad not in ACTIVIDADES:
        raise HTTPException(422, "Actividad de mar no válida. Opciones: " + ", ".join(ACTIVIDADES))
    http = request.app.state.http
    marine, summary, o = await asyncio.gather(mar_mod.fetch(http, lat, lon), get_summary(http, lat, lon),
                                              orientacion(http, lat, lon) if orientacion_mar is None else asyncio.sleep(0, orientacion_mar),
                                              return_exceptions=True)
    if isinstance(marine, Exception):
        raise HTTPException(502, "Fuente de oleaje no disponible") from marine
    r = construir(marine, None if isinstance(summary, Exception) else summary, actividad, None if isinstance(o, Exception) else o)
    if isinstance(summary, Exception) and r.get("hay_mar"):
        r["nota"] = "Sin datos de viento ahora (fuente de modelos caída): solo cuenta el oleaje. " + r["nota"]
    return {"ubicacion": {"lat": lat, "lon": lon}, **r}
