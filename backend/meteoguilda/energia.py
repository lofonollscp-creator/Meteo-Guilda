"""Energía en casa: producción solar prevista de tus placas y precio horario de la luz (PVPC) para elegir cuándo poner la lavadora,
cargar el coche o encender la bomba de calor.

PRODUCCIÓN. Irradiancia sobre el plano de tus placas (global_tilted_irradiance de Open-Meteo con tu inclinación y orientación) y temperatura:
kWh por hora = kWp × G/1000 × (1 − pérdidas) × (1 − 0,4 %/°C por encima de 25 °C de célula), con la célula a T + G/800 × 25. Orientativo.

PRECIO. PVPC horario de Red Eléctrica (apidatos.ree.es, público, caché de 30 min; el de mañana sale hacia las 20:30). Solo en España
(península, Baleares y Canarias); fuera, solo el sol.

MEJORES HORAS. Para un consumo de X kWh repartido en N horas seguidas, en las próximas 36 h: lo que pagarías de la red
(lo que no cubren las placas × precio) y el % que cubre el sol. Con precio se ordena por coste; sin él, por cobertura solar."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import db, openmeteo
from .account import current

router = APIRouter()
REE_URL = "https://apidatos.ree.es/es/datos/mercados/precios-mercados-tiempo-real"
PRECIOS_TTL_S = 1800
RAD_TTL_S = 3600
HORIZONTE_H = 36
PERDIDAS = 0.14
_precios: dict = {"t": 0.0, "lista": None, "intento": 0.0}
_rad: dict[tuple, tuple[float, dict]] = {}


class Instalacion(BaseModel):
    kwp: float = Field(0, ge=0, le=100)                       # 0 = sin placas: solo precio
    inclinacion: float = Field(30, ge=0, le=90)
    orientacion: float = Field(180, ge=0, lt=360)             # brújula: 180 = sur, 90 = este, 270 = oeste
    consumo_kwh: float = Field(2, gt=0, le=60)                # lo que vas a gastar (lavadora ≈ 1–2 kWh, coche ≈ 10–40)
    duracion_h: int = Field(2, ge=1, le=8)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


def en_espana(lat: float, lon: float) -> bool:
    return (35.9 <= lat <= 43.9 and -9.4 <= lon <= 4.4) or (27.5 <= lat <= 29.5 and -18.2 <= lon <= -13.3)


# ---------- fuentes ----------
def leer_ree(d: dict) -> list[dict]:
    """[{utc: 'YYYY-MM-DDTHH', eur_kwh}] del PVPC (si viniera cuartohorario, media por hora)."""
    por_hora: dict[str, list[float]] = {}
    for inc in d.get("included") or []:
        if inc.get("type") != "PVPC" and "PVPC" not in str((inc.get("attributes") or {}).get("title", "")):
            continue
        for v in inc["attributes"].get("values") or []:
            try:
                t = datetime.fromisoformat(v["datetime"]).astimezone(timezone.utc)
                por_hora.setdefault(t.strftime("%Y-%m-%dT%H"), []).append(float(v["value"]) / 1000)
            except (KeyError, TypeError, ValueError):
                continue
    return [{"utc": k, "eur_kwh": round(sum(x) / len(x), 4)} for k, x in sorted(por_hora.items())]


async def precios(http: httpx.AsyncClient) -> list[dict] | None:
    """PVPC de hoy y mañana (hora peninsular), compartido: como mucho una descarga cada 30 min (10 min de espera si falla)."""
    ahora = time.time()
    if _precios["lista"] is not None and ahora - _precios["t"] < PRECIOS_TTL_S:
        return _precios["lista"]
    if ahora - _precios["intento"] < 600 and _precios["lista"] is None:
        return None
    _precios["intento"] = ahora
    hoy = datetime.now(timezone(timedelta(hours=1))).date()
    try:
        r = await http.get(REE_URL, params={"start_date": f"{hoy}T00:00", "end_date": f"{hoy + timedelta(days=1)}T23:59", "time_trunc": "hour"},
                           timeout=20, headers={"Accept": "application/json"})
        r.raise_for_status()
        lista = leer_ree(r.json())
    except (httpx.HTTPError, ValueError):
        return _precios["lista"] if ahora - _precios["t"] < 6 * 3600 else None
    if lista:
        _precios.update(t=ahora, lista=lista)
    return lista or _precios["lista"]


async def radiacion(http: httpx.AsyncClient, lat: float, lon: float, inclinacion: float, orientacion: float) -> dict:
    k = (round(lat, 1), round(lon, 1), round(inclinacion), round(orientacion))
    hit = _rad.get(k)
    if hit and time.time() - hit[0] < RAD_TTL_S:
        return hit[1]
    az = (orientacion % 360) - 180                               # Open-Meteo: 0 = sur, −90 = este, 90 = oeste
    r = await http.get(openmeteo.URL, params={"latitude": lat, "longitude": lon, "hourly": "global_tilted_irradiance,temperature_2m",
                                              "tilt": round(inclinacion), "azimuth": round(az), "forecast_days": 3, "timezone": "auto"}, timeout=30)
    r.raise_for_status()
    d = r.json()
    if len(_rad) > 500:
        _rad.clear()
    _rad[k] = (time.time(), d)
    return d


# ---------- cálculo ----------
def kwh_hora(kwp: float, g: float | None, t: float | None) -> float:
    if not kwp or not g or g <= 0:
        return 0.0
    tc = (t if t is not None else 15) + g / 800 * 25
    return max(0.0, kwp * g / 1000 * (1 - PERDIDAS) * (1 - 0.004 * max(0.0, tc - 25)))


def horas(rad: dict | None, lista_precios: list[dict] | None, inst: dict, ahora: datetime) -> list[dict]:
    """Horas desde ahora (36 h): hora local, producción kWh y precio €/kWh (o None)."""
    pre = {p["utc"]: p["eur_kwh"] for p in lista_precios or []}
    out = []
    if rad:
        h, off = rad["hourly"], timedelta(seconds=rad.get("utc_offset_seconds", 0))
        for i, loc in enumerate(h["time"]):
            utc = datetime.fromisoformat(loc).replace(tzinfo=timezone.utc) - off
            if utc + timedelta(hours=1) <= ahora or utc > ahora + timedelta(hours=HORIZONTE_H):
                continue
            g = (h.get("global_tilted_irradiance") or [None] * len(h["time"]))[i]
            t = (h.get("temperature_2m") or [None] * len(h["time"]))[i]
            out.append({"hora": loc, "utc": utc.strftime("%Y-%m-%dT%H"), "kwh": round(kwh_hora(inst["kwp"], g, t), 2),
                        "irradiancia_wm2": None if g is None else round(g), "eur_kwh": pre.get(utc.strftime("%Y-%m-%dT%H"))})
    else:
        # sin sol (solo precio): las horas del PVPC en hora peninsular
        for p in lista_precios or []:
            utc = datetime.strptime(p["utc"], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
            if utc + timedelta(hours=1) <= ahora or utc > ahora + timedelta(hours=HORIZONTE_H):
                continue
            loc = utc.astimezone(_madrid(utc)).strftime("%Y-%m-%dT%H:00")
            out.append({"hora": loc, "utc": p["utc"], "kwh": 0.0, "irradiancia_wm2": None, "eur_kwh": p["eur_kwh"]})
    return out


def _madrid(utc: datetime):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Europe/Madrid")
    except Exception:  # noqa: BLE001
        return timezone(timedelta(hours=1))


def periodo_2_0td(loc: str) -> str:
    """Periodo de la tarifa 2.0TD por la hora local: punta (10–14 y 18–22 de lunes a viernes), llano (8–10, 14–18 y 22–24) y valle
    (0–8 y todo el fin de semana; los festivos nacionales también son valle, aquí no se distinguen)."""
    d = datetime.fromisoformat(loc)
    if d.weekday() >= 5 or d.hour < 8:
        return "valle"
    return "punta" if 10 <= d.hour < 14 or 18 <= d.hour < 22 else "llano"


def niveles(hs: list[dict]) -> list[dict]:
    """Añade a cada hora con precio su `nivel` (barata / media / cara, por tercios de los precios de esas horas: barata hasta el percentil 33,
    cara por encima del 67) y su `periodo` 2.0TD. Si casi no hay diferencia (< 1 cént.), todas son «media». Devuelve la misma lista."""
    ps = sorted(x["eur_kwh"] for x in hs if x.get("eur_kwh") is not None)
    n = len(ps)
    for x in hs:
        p = x.get("eur_kwh")
        if p is None or n < 3 or ps[-1] - ps[0] < 0.01:
            x["nivel"] = None if p is None else "media"
        else:
            q1, q2 = ps[(n - 1) // 3], ps[2 * (n - 1) // 3]
            x["nivel"] = "barata" if p <= q1 and p < ps[-1] else "cara" if p > q2 else "media"
        if "hora" in x:
            x["periodo"] = periodo_2_0td(x["hora"])
    return hs


def tramos(hs: list[dict]) -> list[dict]:
    """Horas seguidas del mismo nivel juntas: [{desde, hasta, nivel, precio_medio_eur_kwh, horas}] (para pintar la franja del día)."""
    out: list[dict] = []
    for x in hs:
        if x.get("eur_kwh") is None:
            continue
        u = out[-1] if out else None
        if u and u["nivel"] == x["nivel"] and u["hasta"] == x["hora"][:16]:
            u["_p"].append(x["eur_kwh"])
            u["hasta"] = _mas_una(x["hora"])
        else:
            out.append({"desde": x["hora"][:16], "hasta": _mas_una(x["hora"]), "nivel": x["nivel"], "_p": [x["eur_kwh"]]})
    for t in out:
        ps = t.pop("_p")
        t["precio_medio_eur_kwh"], t["horas"] = round(sum(ps) / len(ps), 4), len(ps)
    return out


def bloque_mas_barato(hs: list[dict], duracion_h: int, hasta_h: int = 24) -> dict | None:
    """Las `duracion_h` horas seguidas más baratas de las próximas `hasta_h` (solo precio): {desde, hasta, eur_kwh} o None."""
    con = [x for x in hs[:hasta_h] if x.get("eur_kwh") is not None]
    mejor = None
    for i in range(0, len(con) - duracion_h + 1):
        b = con[i:i + duracion_h]
        if any(_mas_una(b[k]["hora"]) != b[k + 1]["hora"][:16] for k in range(len(b) - 1)):
            continue                                              # hueco en los precios: no son horas seguidas
        m = sum(x["eur_kwh"] for x in b) / len(b)
        if mejor is None or m < mejor["eur_kwh"] - 1e-9:
            mejor = {"desde": b[0]["hora"][:16], "hasta": _mas_una(b[-1]["hora"]), "eur_kwh": round(m, 4)}
    return mejor


def ventanas(hs: list[dict], consumo_kwh: float, duracion_h: int, top: int = 3) -> list[dict]:
    """Bloques de `duracion_h` horas seguidas: coste de red, % cubierto por el sol. Los `top` mejores sin solaparse."""
    c = consumo_kwh / duracion_h
    cand = []
    for i in range(0, len(hs) - duracion_h + 1):
        b = hs[i:i + duracion_h]
        sol = sum(min(c, x["kwh"]) for x in b)
        con_precio = all(x["eur_kwh"] is not None for x in b)
        coste = sum(max(0.0, c - x["kwh"]) * x["eur_kwh"] for x in b) if con_precio else None
        precio_medio = sum(x["eur_kwh"] for x in b) / len(b) if con_precio else None
        cand.append({"desde": b[0]["hora"], "hasta": _mas_una(b[-1]["hora"]), "i": i, "coste_eur": None if coste is None else round(coste, 3),
                     "solar_pct": round(100 * sol / consumo_kwh), "precio_medio_eur_kwh": None if precio_medio is None else round(precio_medio, 4),
                     "produccion_kwh": round(sum(x["kwh"] for x in b), 2)})
    if any(x["coste_eur"] is not None for x in cand):
        cand = [x for x in cand if x["coste_eur"] is not None]
        cand.sort(key=lambda x: (x["coste_eur"], -x["solar_pct"], x["i"]))
    else:
        cand.sort(key=lambda x: (-x["solar_pct"], x["i"]))
    elegidas: list[dict] = []
    for x in cand:
        if all(abs(x["i"] - y["i"]) >= duracion_h for y in elegidas):
            elegidas.append(x)
        if len(elegidas) == top:
            break
    peor = max((x["coste_eur"] for x in cand if x["coste_eur"] is not None), default=None)
    for x in elegidas:
        x["ahorro_vs_peor_eur"] = round(peor - x["coste_eur"], 3) if peor is not None and x["coste_eur"] is not None else None
        x.pop("i")
    return elegidas


def _mas_una(loc: str) -> str:
    return (datetime.fromisoformat(loc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")


def _dia(loc: str, hoy: str) -> str:
    d = loc[:10]
    if d == hoy:
        return "hoy"
    if d == (datetime.fromisoformat(hoy) + timedelta(days=1)).strftime("%Y-%m-%d"):
        return "mañana"
    return f"el {d[8:10]}/{d[5:7]}"


def calcular(rad: dict | None, lista_precios: list[dict] | None, inst: dict, ahora: datetime | None = None) -> dict:
    ahora = ahora or datetime.now(timezone.utc)
    hs = niveles(horas(rad, lista_precios, inst, ahora))
    vs = ventanas(hs, inst["consumo_kwh"], inst["duracion_h"]) if hs else []
    hoy = hs[0]["hora"][:10] if hs else ahora.strftime("%Y-%m-%d")
    por_dia: dict[str, float] = {}
    for x in hs:
        por_dia[x["hora"][:10]] = por_dia.get(x["hora"][:10], 0) + x["kwh"]
    con_precio = [x for x in hs if x["eur_kwh"] is not None]
    precio = None
    if con_precio:
        mn, mx = min(con_precio, key=lambda x: x["eur_kwh"]), max(con_precio, key=lambda x: x["eur_kwh"])
        baratas = sorted(con_precio, key=lambda x: x["eur_kwh"])[:4]
        precio = {"ahora_eur_kwh": hs[0]["eur_kwh"], "min": {"hora": mn["hora"], "eur_kwh": mn["eur_kwh"]}, "max": {"hora": mx["hora"], "eur_kwh": mx["eur_kwh"]},
                  "media_eur_kwh": round(sum(x["eur_kwh"] for x in con_precio) / len(con_precio), 4),
                  "horas_baratas": sorted(x["hora"] for x in baratas), "hasta": con_precio[-1]["hora"],
                  "nivel_ahora": hs[0].get("nivel"), "tramos": tramos(hs)}
    return {"instalacion": {k: inst.get(k) for k in ("kwp", "inclinacion", "orientacion", "consumo_kwh", "duracion_h")},
            "horas": hs, "ventanas": vs, "produccion_por_dia_kwh": {k: round(v, 1) for k, v in por_dia.items()}, "precio": precio,
            "frase": frase(vs, inst, hoy, precio, por_dia), "tarifa": "PVPC (Red Eléctrica)" if precio else None}


def frase(vs: list[dict], inst: dict, hoy: str, precio: dict | None, por_dia: dict) -> str:
    if not vs:
        return "Sin datos de sol ni de precio para las próximas horas."
    w = vs[0]
    cuando = f"{_dia(w['desde'], hoy)} de {w['desde'][11:16]} a {w['hasta'][11:16]}"
    t = f"Mejor momento para {inst['consumo_kwh']:g} kWh en {inst['duracion_h']} h: {cuando}"
    extra = []
    if inst["kwp"] and w["solar_pct"]:
        extra.append(f"tus placas cubren ~{w['solar_pct']} %")
    if w["coste_eur"] is not None:
        extra.append(f"te costaría ~{w['coste_eur']:.2f} €".replace(".", ","))
        if w.get("ahorro_vs_peor_eur"):
            extra.append(f"{w['ahorro_vs_peor_eur']:.2f} € menos que en la peor hora".replace(".", ","))
    t += (" (" + ", ".join(extra) + ")." if extra else ".")
    if inst["kwp"] and por_dia.get(hoy) is not None:
        t += f" Producción prevista hoy: {por_dia[hoy]:.1f} kWh".replace(".", ",", 1) + "."
    if precio and precio.get("ahora_eur_kwh") is not None:
        t += f" Luz ahora: {precio['ahora_eur_kwh']:.3f} €/kWh".replace(".", ",") + "."
    return t


async def datos(http: httpx.AsyncClient, lat: float, lon: float, inst: dict) -> dict:
    """Fuentes de un cálculo (sol si hay placas, precio si es España), en paralelo; una fuente caída no tumba la otra."""
    tareas = [radiacion(http, lat, lon, inst["inclinacion"], inst["orientacion"]) if inst["kwp"] else asyncio.sleep(0, None),
              precios(http) if en_espana(lat, lon) else asyncio.sleep(0, None)]
    rad, pre = await asyncio.gather(*tareas, return_exceptions=True)
    return {"rad": None if isinstance(rad, Exception) else rad, "precios": None if isinstance(pre, Exception) else pre,
            "fallo_sol": isinstance(rad, Exception)}


# ---------- guardado (cuenta) ----------
def guardada(sub: str) -> dict | None:
    with db.pool().connection() as con:
        r = con.execute("SELECT datos FROM energia_instalaciones WHERE sub = %s", [sub]).fetchone()
    return r["datos"] if r else None


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM energia_instalaciones WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> dict | None:
    return guardada(sub)


# ---------- API ----------
async def _respuesta(request: Request, lat: float, lon: float, inst: dict) -> dict:
    from .main import limit
    limit(request, "point")
    d = await datos(request.app.state.http, lat, lon, inst)
    if d["rad"] is None and d["precios"] is None:
        if inst["kwp"] or en_espana(lat, lon):
            raise HTTPException(502, "Fuentes de sol y de precio no disponibles ahora")
        raise HTTPException(422, "Sin placas (kwp) y fuera de España no hay nada que calcular")
    r = calcular(d["rad"], d["precios"], inst)
    nota = ["Producción orientativa a partir de la irradiancia prevista (Open-Meteo) sobre el plano de tus placas."]
    if not en_espana(lat, lon):
        nota.append("El precio horario (PVPC) solo está para España.")
    elif d["precios"] is None:
        nota.append("Precio de Red Eléctrica no disponible ahora.")
    return {"ubicacion": {"lat": lat, "lon": lon}, **r, "nota": " ".join(nota)}


@router.get("/api/energia")
async def energia(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), kwp: float = Query(0, ge=0, le=100),
                  inclinacion: float = Query(30, ge=0, le=90), orientacion: float = Query(180, ge=0, lt=360),
                  consumo_kwh: float = Query(2, gt=0, le=60), duracion_h: int = Query(2, ge=1, le=8)):
    """Mejores horas para gastar `consumo_kwh` en `duracion_h` horas seguidas (36 h): coste con PVPC, % que cubren tus placas
    (kwp, inclinación, orientación en grados de brújula: 180 = sur), producción por hora y por día y precio de la luz."""
    inst = Instalacion(kwp=kwp, inclinacion=inclinacion, orientacion=orientacion, consumo_kwh=consumo_kwh, duracion_h=duracion_h).model_dump()
    return await _respuesta(request, lat, lon, inst)


def proximas(lista: list[dict], ahora: datetime) -> dict:
    """Precio de la luz desde la hora en curso: cada hora con su nivel (barata/media/cara, por tercios de estas horas) y periodo 2.0TD,
    la hora de ahora, mínimo, máximo, media, tramos del mismo nivel y los bloques más baratos de 1, 2, 3 y 4 h."""
    tz = _madrid(ahora)
    hs = []
    for p in lista:
        u = datetime.strptime(p["utc"], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
        if u + timedelta(hours=1) <= ahora:
            continue
        hs.append({"hora": u.astimezone(tz).strftime("%Y-%m-%dT%H:00"), "utc": p["utc"], "eur_kwh": p["eur_kwh"]})
    niveles(hs)
    if not hs:
        return {"horas": [], "ahora": None, "resumen": None, "tramos": [], "mejores_bloques": {}, "frase": "Aún no hay precios para las próximas horas."}
    mn, mx = min(hs, key=lambda x: x["eur_kwh"]), max(hs, key=lambda x: x["eur_kwh"])
    media = sum(x["eur_kwh"] for x in hs) / len(hs)
    bloques = {f"{h}h": bloque_mas_barato(hs, h, 36) for h in (1, 2, 3, 4)}
    a = hs[0]
    t = f"Ahora la luz está a {a['eur_kwh']:.3f} €/kWh ({a['nivel']})".replace(".", ",", 1)
    b = bloques["1h"]
    if b and b["desde"] != a["hora"][:16]:
        t += f"; la hora más barata es {_dia(b['desde'], a['hora'][:10])} a las {b['desde'][11:16]} ({b['eur_kwh']:.3f} €/kWh)".replace(".", ",", 1)
    t += f". Precios conocidos hasta {_hasta(hs[-1]['hora'], a['hora'][:10])}."
    return {"horas": hs, "ahora": a, "resumen": {"min": {"hora": mn["hora"], "eur_kwh": mn["eur_kwh"]}, "max": {"hora": mx["hora"], "eur_kwh": mx["eur_kwh"]},
                                                  "media_eur_kwh": round(media, 4)},
            "tramos": tramos(hs), "mejores_bloques": bloques, "frase": t}


def _hasta(ultima: str, hoy: str) -> str:
    """Fin de la última hora con precio en palabras: «medianoche», «el final de mañana» o «mañana a las 01:00»."""
    fin = _mas_una(ultima)
    if fin[11:16] == "00:00":
        d = _dia(ultima, hoy)
        return "medianoche" if d == "hoy" else f"el final de {d}"
    return f"{_dia(fin, hoy)} a las {fin[11:16]}"


@router.get("/api/energia/precios")
async def precios_api(request: Request):
    """Precio horario de la luz (PVPC, €/kWh) de hoy y, desde las ~20:30, de mañana (`precios`, horas en UTC y en hora peninsular), y
    `proximas`: desde la hora en curso, cada hora con su nivel (barata/media/cara) y periodo 2.0TD, la de ahora, resumen, tramos y
    los bloques más baratos de 1–4 h."""
    from .main import limit
    limit(request, "point")
    lista = await precios(request.app.state.http)
    if lista is None:
        raise HTTPException(502, "Precio de Red Eléctrica no disponible ahora")
    ahora = datetime.now(timezone.utc)
    tz = _madrid(ahora)
    return {"precios": [{**p, "hora": datetime.strptime(p["utc"], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(tz).strftime("%Y-%m-%dT%H:00")} for p in lista],
            "proximas": proximas(lista, ahora),
            "tarifa": "PVPC 2.0TD (Red Eléctrica, apidatos.ree.es)", "unidad": "€/kWh",
            "nota": "Término de energía del PVPC, sin impuestos ni término de potencia."}


@router.get("/api/energia/instalacion")
def ver_instalacion(request: Request):
    """Tus placas y tu consumo típico guardados (o null)."""
    return {"instalacion": guardada(current(request)["sub"])}


@router.put("/api/energia/instalacion")
def guardar_instalacion(request: Request, b: Instalacion):
    """Guarda tus placas (kWp, inclinación, orientación), tu consumo típico y el lugar (redondeado a ~1 km)."""
    sub = current(request)["sub"]
    d = b.model_dump()
    if d["lat"] is not None and d["lon"] is not None:
        d["lat"], d["lon"] = round(d["lat"], 2), round(d["lon"], 2)
    with db.pool().connection() as con:
        con.execute("INSERT INTO energia_instalaciones (sub, datos) VALUES (%s, %s) ON CONFLICT (sub) DO UPDATE SET datos = EXCLUDED.datos, actualizada = now()",
                    [sub, json.dumps(d)])
    return {"instalacion": d}


@router.delete("/api/energia/instalacion", status_code=204)
def borrar_instalacion(request: Request):
    borrar_de(current(request)["sub"])


@router.get("/api/energia/mia")
async def mia(request: Request, lat: float | None = Query(None, ge=-90, le=90), lon: float | None = Query(None, ge=-180, le=180),
              consumo_kwh: float | None = Query(None, gt=0, le=60), duracion_h: int | None = Query(None, ge=1, le=8)):
    """Lo mismo que /api/energia con tus placas guardadas (y su lugar, si no das lat/lon)."""
    inst = guardada(current(request)["sub"])
    if not inst:
        raise HTTPException(404, "No tienes placas guardadas: usa PUT /api/energia/instalacion")
    la, lo = (lat, lon) if lat is not None and lon is not None else (inst.get("lat"), inst.get("lon"))
    if la is None or lo is None:
        raise HTTPException(422, "Indica lat y lon (tu instalación no tiene lugar guardado)")
    inst = {**inst, **({"consumo_kwh": consumo_kwh} if consumo_kwh else {}), **({"duracion_h": duracion_h} if duracion_h else {})}
    return await _respuesta(request, la, lo, inst)
