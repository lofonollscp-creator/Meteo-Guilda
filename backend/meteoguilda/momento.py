"""El tiempo en un momento concreto: «¿necesito paraguas para la cena del jueves a las 21:00?».

La app lee tu calendario EN EL IPHONE y solo manda el lugar (coordenadas) y la hora de cada cita, nunca el título ni las personas; aquí no
se guarda nada. Sale del resumen por tramos de 3 h de la media de modelos (5 días como mucho): temperatura, lluvia y cuántos modelos la dan,
nieve, viento, nubes, confianza y unos consejos (paraguas, abrigo…), más los avisos oficiales vigentes a esa hora."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import avisos as avisos_mod

router = APIRouter()
PASO_H = 3
MAX_MOMENTOS = 20
LLUVIA_MM = 0.2          # un modelo «da lluvia» en el tramo si suma al menos esto


class Momento(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    hora: datetime
    id: str | None = Field(None, max_length=80)          # lo que quiera el cliente para casar la respuesta (nunca el título de la cita)


class MomentosIn(BaseModel):
    momentos: list[Momento] = Field(min_length=1, max_length=MAX_MOMENTOS)


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def indice(summary: dict, cuando: datetime) -> int | None:
    """Índice del tramo de 3 h que contiene `cuando` (las horas del resumen son locales del punto). None si queda fuera."""
    off = timedelta(seconds=summary.get("utc_offset_s") or 0)
    for i, s in enumerate(summary.get("steps") or []):
        ini = datetime.fromisoformat(s["time"]).replace(tzinfo=timezone.utc) - off
        if ini <= _utc(cuando) < ini + timedelta(hours=PASO_H):
            return i
    return None


def _v(step: dict, var: str, k: str = "mean"):
    x = step.get(var)
    return x.get(k) if isinstance(x, dict) else None


def evaluar(summary: dict, i: int) -> dict:
    """Lo que dice la media de modelos en el tramo i, con consejos. Puro."""
    s = summary["steps"][i]
    lluvia_mod = [serie[i] for serie in ((summary.get("por_modelo") or {}).get("precipitation") or {}).values() if i < len(serie) and serie[i] is not None]
    prob = round(100 * sum(1 for x in lluvia_mod if x >= LLUVIA_MM) / len(lluvia_mod)) if lluvia_mod else None
    temp, lluvia, nieve = _v(s, "temperature_2m"), _v(s, "precipitation") or 0, _v(s, "snowfall") or 0
    viento = round(_v(s, "wind_speed_10m") * 3.6) if _v(s, "wind_speed_10m") is not None else None
    racha = round(_v(s, "wind_gusts_10m", "max") * 3.6) if _v(s, "wind_gusts_10m", "max") is not None else None
    nubes, cape = _v(s, "cloud_cover"), _v(s, "cape", "max") or 0
    consejos = []
    if nieve >= 0.5:
        consejos.append("Puede nevar: calzado que agarre y margen para llegar")
    elif (prob is not None and prob >= 40) or lluvia >= 0.5:
        consejos.append("Lleva paraguas")
    elif prob is not None and prob >= 20:
        consejos.append("Algún modelo da lluvia: un paraguas pequeño por si acaso")
    if cape >= 800 and lluvia >= 0.5:
        consejos.append("Posibles tormentas: mejor bajo techo")
    if racha is not None and racha >= 60:
        consejos.append(f"Rachas fuertes ({racha} km/h): cuidado con terrazas, toldos y paraguas")
    elif racha is not None and racha >= 45:
        consejos.append(f"Viento racheado ({racha} km/h)")
    if temp is not None and temp <= 3:
        consejos.append("Hará mucho frío: abrigo, gorro y guantes")
    elif temp is not None and temp <= 10:
        consejos.append("Lleva abrigo")
    elif temp is not None and temp >= 30:
        consejos.append("Calor: ropa ligera y agua")
    if nieve >= 0.5:
        cielo = "Nieve"
    elif lluvia >= 2:
        cielo = "Lluvia"
    elif lluvia >= LLUVIA_MM:
        cielo = "Lluvia débil"
    elif nubes is not None and nubes >= 75:
        cielo = "Nublado"
    elif nubes is not None and nubes >= 35:
        cielo = "Intervalos de nubes"
    else:
        cielo = "Despejado" if nubes is not None else None
    return {"tramo": s["time"], "temp_c": temp, "temp_min_c": _v(s, "temperature_2m", "min"), "temp_max_c": _v(s, "temperature_2m", "max"),
            "lluvia_mm": round(lluvia, 1), "prob_lluvia_pct": prob, "modelos": len(lluvia_mod) or None, "nieve_cm": round(nieve, 1) if nieve else 0,
            "viento_kmh": viento, "racha_kmh": racha, "nubes_pct": round(nubes) if nubes is not None else None, "cielo": cielo,
            "confianza": s.get("confidence"), "consejos": consejos or ["Nada especial: sin lluvia, viento ni temperaturas extremas"]}


def frase(r: dict) -> str:
    partes = [x for x in (r.get("cielo"), f"{round(r['temp_c'])}°" if r.get("temp_c") is not None else None,
                          f"{r['prob_lluvia_pct']} % de modelos con lluvia" if r.get("prob_lluvia_pct") else None) if x]
    return ", ".join(partes) + ". " + r["consejos"][0] + "."


def avisos_a_la_hora(lista: list[dict] | None, lat: float, lon: float, cuando: datetime) -> list[dict]:
    out = []
    for a in avisos_mod.para_punto(lista, lat, lon)["avisos"]:
        try:
            d = datetime.fromisoformat(str(a.get("desde")).replace("Z", "+00:00")) if a.get("desde") else None
            h = datetime.fromisoformat(str(a.get("hasta")).replace("Z", "+00:00")) if a.get("hasta") else None
        except ValueError:
            d = h = None
        if (d is None or _utc(d) <= _utc(cuando)) and (h is None or _utc(cuando) <= _utc(h)):
            out.append({k: a.get(k) for k in ("evento", "nivel", "color", "zona", "desde", "hasta")})
    return out


async def calcular(http: httpx.AsyncClient, momentos: list[Momento], ahora: datetime | None = None) -> list[dict]:
    from .main import get_summary
    ahora = ahora or datetime.now(timezone.utc)
    claves = {(round(m.lat, 2), round(m.lon, 2)) for m in momentos}
    res = await asyncio.gather(*(get_summary(http, la, lo) for la, lo in claves), return_exceptions=True)
    resumenes = dict(zip(claves, res))
    try:
        lista = await avisos_mod.todos(http)
    except Exception:  # noqa: BLE001
        lista = None
    out = []
    for m in momentos:
        base = {"id": m.id, "lat": round(m.lat, 3), "lon": round(m.lon, 3), "hora": _utc(m.hora).isoformat()}
        s = resumenes[(round(m.lat, 2), round(m.lon, 2))]
        if isinstance(s, Exception):
            out.append({**base, "disponible": False, "motivo": "Fuente de modelos no disponible"})
            continue
        if _utc(m.hora) < ahora - timedelta(hours=PASO_H):
            out.append({**base, "disponible": False, "motivo": "Ya ha pasado"})
            continue
        i = indice(s, m.hora)
        if i is None:
            out.append({**base, "disponible": False, "motivo": "Demasiado lejos: la previsión llega a 5 días"})
            continue
        r = evaluar(s, i)
        av = avisos_a_la_hora(lista, m.lat, m.lon, m.hora)
        if av:
            r["consejos"].insert(0, f"Aviso oficial {av[0]['color']}: {av[0]['evento']}")
        out.append({**base, "disponible": True, **r, "avisos": av, "frase": frase(r)})
    return out


@router.get("/api/prevision/momento")
async def uno(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), hora: datetime = Query(...)):
    """El tiempo en un lugar a una hora (hasta 5 días): temperatura, lluvia y % de modelos que la dan, viento, nubes, consejos y avisos."""
    from .main import limit
    limit(request, "point")
    return (await calcular(request.app.state.http, [Momento(lat=lat, lon=lon, hora=hora)]))[0]


@router.post("/api/prevision/momento")
async def varios(request: Request, b: MomentosIn):
    """Hasta 20 momentos de una vez (las citas del calendario de la app: solo lugar y hora, sin títulos). No se guarda nada."""
    from .main import limit
    limit(request, "point")
    if len({(round(m.lat, 2), round(m.lon, 2)) for m in b.momentos}) > 8:
        raise HTTPException(422, "Como mucho 8 lugares distintos por consulta")
    return {"momentos": await calcular(request.app.state.http, b.momentos)}
