"""Mis actividades: cada persona define las suyas con SUS límites («correr: 8–24 °C, rachas < 30 km/h, sin lluvia, de 7 a 21 h, entre semana»)
y la API busca las franjas de los próximos 5 días en que se cumplen todos, con la media de modelos por tramos de 3 h y el % de modelos que dan lluvia.

Parte de las plantillas de activities.py (senderismo, ciclismo, dron, colada, estrellas, playa), que se pueden copiar y retocar. Una actividad
puede llevar su lugar (la playa, el monte) o usar el que se pida. Con `avisar`, se crea una alerta de tipo «actividad» (alertas.py) que avisa una
vez por franja cuando se abre una en las próximas 36 h.

Todo por reglas, sin IA. Se guarda en la cuenta (nombre, límites, franja y lugar redondeado a ~1 km): se borra con ella y sale en la descarga de datos."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import activities, db
from .account import current

router = APIRouter()
MAX_ACTIVIDADES = 12
PASO_H = 3
LLUVIA_MODELO_MM = 0.2                   # un modelo «da lluvia» en el tramo si suma al menos esto (como momento.py)
CAPE_TORMENTA = 300
DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


class Limites(BaseModel):
    """Todos opcionales: lo que no se indique no cuenta. Viento y rachas en km/h; lluvia en mm por tramo de 3 h."""
    temp_min: float | None = Field(None, ge=-40, le=50)
    temp_max: float | None = Field(None, ge=-40, le=50)
    viento_max: float | None = Field(None, ge=2, le=150)
    racha_max: float | None = Field(None, ge=5, le=200)
    lluvia_max: float | None = Field(None, ge=0, le=30)
    prob_lluvia_max: int | None = Field(None, ge=0, le=100)
    nubes_max: int | None = Field(None, ge=0, le=100)
    humedad_max: int | None = Field(None, ge=10, le=100)
    sin_tormenta: bool = True


class Lugar(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


class ActividadIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=40)
    icono: str | None = Field(None, max_length=40)              # símbolo de la app (SF Symbols); la web pone uno genérico
    base: str | None = Field(None, max_length=20)               # plantilla de la que sale (si no se dan límites, se copian los suyos)
    limites: Limites | None = None
    desde: int | None = Field(None, ge=0, le=23)                # franja en hora local del lugar; si desde > hasta, cruza la medianoche
    hasta: int | None = Field(None, ge=1, le=24)                # sin ellas: la franja de la plantilla, o de 8 a 20
    dias: list[int] = Field(default_factory=lambda: list(range(7)), min_length=1, max_length=7)       # 0 = lunes … 6 = domingo
    duracion_h: int = Field(2, ge=1, le=12)                     # lo mínimo que tiene que durar la franja
    lugar: Lugar | None = None
    avisar: bool = False


class ActividadPatch(BaseModel):
    nombre: str | None = Field(None, min_length=1, max_length=40)
    icono: str | None = Field(None, max_length=40)
    limites: Limites | None = None
    desde: int | None = Field(None, ge=0, le=23)
    hasta: int | None = Field(None, ge=1, le=24)
    dias: list[int] | None = Field(None, min_length=1, max_length=7)
    duracion_h: int | None = Field(None, ge=1, le=12)
    lugar: Lugar | None = None
    quitar_lugar: bool = False
    avisar: bool | None = None


class ProbarIn(BaseModel):
    """Una actividad sin guardar (para el editor o sin cuenta), en un lugar."""
    actividad: ActividadIn
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


# ---------- plantillas ----------
def limites_de_plantilla(clave: str) -> dict:
    a = activities.ACTIVITIES[clave]
    return {"temp_min": a["t"][0], "temp_max": a["t"][1], "viento_max": a["viento"], "racha_max": a["racha"],
            "lluvia_max": 0.0 if a["lluvia"] >= 100 else 0.3, "prob_lluvia_max": 30 if a["lluvia"] >= 100 else 50,
            "nubes_max": a.get("nubes"), "humedad_max": a.get("hum"), "sin_tormenta": bool(a.get("cape"))}


ICONOS = {"senderismo": "figure.hiking", "ciclismo": "bicycle", "dron": "airplane", "colada": "tshirt", "estrellas": "moon.stars", "playa": "beach.umbrella"}


def plantillas() -> list[dict]:
    return [{"base": k, "nombre": v["label"], "icono": ICONOS.get(k), "desde": v["horas"][0], "hasta": v["horas"][1] or 24, "dias": list(range(7)),
             "duracion_h": 2, "limites": limites_de_plantilla(k)} for k, v in activities.ACTIVITIES.items()]


def limpiar(a: ActividadIn) -> dict:
    """La actividad lista para guardar (422 con un texto claro si no vale)."""
    if a.base is not None and a.base not in activities.ACTIVITIES:
        raise HTTPException(422, "Plantilla desconocida. Opciones: " + ", ".join(activities.ACTIVITIES))
    lim = a.limites.model_dump() if a.limites else (limites_de_plantilla(a.base) if a.base else None)
    if lim is None:
        raise HTTPException(422, "Indica algún límite (temperatura, viento, rachas, lluvia…) o parte de una plantilla")
    _comprobar_limites(lim)
    franja = activities.ACTIVITIES[a.base]["horas"] if a.base else (8, 20)
    desde = franja[0] if a.desde is None else a.desde
    hasta = (franja[1] or 24) if a.hasta is None else a.hasta
    if desde == hasta:
        raise HTTPException(422, "La franja horaria no puede empezar y acabar a la misma hora")
    dias = sorted({d for d in a.dias if 0 <= d <= 6})
    if not dias:
        raise HTTPException(422, "Elige al menos un día de la semana (0 = lunes … 6 = domingo)")
    lugar = {"lat": round(a.lugar.lat, 2), "lon": round(a.lugar.lon, 2), "nombre": (a.lugar.nombre or "").strip() or None} if a.lugar else None
    return {"nombre": a.nombre.strip(), "icono": a.icono or (ICONOS.get(a.base) if a.base else None), "base": a.base, "limites": lim,
            "desde": desde, "hasta": hasta, "dias": dias, "duracion_h": a.duracion_h, "lugar": lugar}


def _comprobar_limites(lim: dict) -> None:
    if lim.get("temp_min") is not None and lim.get("temp_max") is not None and lim["temp_min"] >= lim["temp_max"]:
        raise HTTPException(422, "La temperatura mínima tiene que ser menor que la máxima")
    if all(lim.get(k) is None for k in ("temp_min", "temp_max", "viento_max", "racha_max", "lluvia_max", "prob_lluvia_max", "nubes_max", "humedad_max")):
        raise HTTPException(422, "Indica algún límite (temperatura, viento, rachas, lluvia…) o parte de una plantilla")


# ---------- cálculo (puro) ----------
def _en_franja(hora: int, desde: int, hasta: int) -> bool:
    return desde <= hora < hasta if desde < hasta else (hora >= desde or hora < hasta)


def _v(step: dict, var: str, k: str = "mean"):
    x = step.get(var)
    return x.get(k) if isinstance(x, dict) else None


def tramo(summary: dict, i: int) -> dict:
    """Los datos de un tramo en las unidades de la persona (°C, km/h, mm, %)."""
    s = summary["steps"][i]
    mods = [serie[i] for serie in ((summary.get("por_modelo") or {}).get("precipitation") or {}).values() if i < len(serie) and serie[i] is not None]
    w, g = _v(s, "wind_speed_10m"), _v(s, "wind_gusts_10m", "max")
    return {"temp_c": _v(s, "temperature_2m"), "viento_kmh": round(w * 3.6) if w is not None else None, "racha_kmh": round(g * 3.6) if g is not None else None,
            "lluvia_mm": round(_v(s, "precipitation") or 0, 1), "prob_lluvia_pct": round(100 * sum(x >= LLUVIA_MODELO_MM for x in mods) / len(mods)) if mods else None,
            "nubes_pct": _v(s, "cloud_cover"), "humedad_pct": _v(s, "relative_humidity_2m"), "cape": _v(s, "cape", "max") or 0, "confianza": s.get("confidence")}


def fallos(t: dict, lim: dict) -> list[str]:
    """Qué límites no se cumplen en el tramo (vacío = se cumplen todos). Un dato que falta no cuenta como fallo."""
    f = []
    if t["temp_c"] is not None:
        if lim.get("temp_min") is not None and t["temp_c"] < lim["temp_min"]:
            f.append(f"frío ({t['temp_c']:.0f} °C)")
        if lim.get("temp_max") is not None and t["temp_c"] > lim["temp_max"]:
            f.append(f"calor ({t['temp_c']:.0f} °C)")
    if lim.get("viento_max") is not None and t["viento_kmh"] is not None and t["viento_kmh"] > lim["viento_max"]:
        f.append(f"viento ({t['viento_kmh']} km/h)")
    if lim.get("racha_max") is not None and t["racha_kmh"] is not None and t["racha_kmh"] > lim["racha_max"]:
        f.append(f"rachas ({t['racha_kmh']} km/h)")
    if lim.get("lluvia_max") is not None and t["lluvia_mm"] > lim["lluvia_max"] + 0.05:
        f.append(f"lluvia ({t['lluvia_mm']:.1f} mm)")
    if lim.get("prob_lluvia_max") is not None and t["prob_lluvia_pct"] is not None and t["prob_lluvia_pct"] > lim["prob_lluvia_max"]:
        f.append(f"{t['prob_lluvia_pct']} % de modelos con lluvia")
    if lim.get("nubes_max") is not None and t["nubes_pct"] is not None and t["nubes_pct"] > lim["nubes_max"]:
        f.append(f"nubes ({t['nubes_pct']:.0f} %)")
    if lim.get("humedad_max") is not None and t["humedad_pct"] is not None and t["humedad_pct"] > lim["humedad_max"]:
        f.append(f"humedad ({t['humedad_pct']:.0f} %)")
    if lim.get("sin_tormenta") and t["cape"] >= CAPE_TORMENTA and t["lluvia_mm"] >= 0.5:
        f.append("riesgo de tormenta")
    return f


def holgura(t: dict, lim: dict) -> int:
    """0-100: cuánto margen deja el tramo respecto a los límites (para ordenar franjas igual de largas)."""
    pen = 0.0
    for clave, valor, escala in (("viento_max", t["viento_kmh"], 1.5), ("racha_max", t["racha_kmh"], 1.0)):
        if lim.get(clave) is not None and valor is not None:
            pen += max(0, 10 - (lim[clave] - valor)) * escala
    if t["temp_c"] is not None:
        for clave, d in (("temp_min", lambda: t["temp_c"] - lim["temp_min"]), ("temp_max", lambda: lim["temp_max"] - t["temp_c"])):
            if lim.get(clave) is not None:
                pen += max(0, 3 - d()) * 4
    pen += (t["prob_lluvia_pct"] or 0) * 0.3 + t["lluvia_mm"] * 20
    return max(0, min(100, round(100 - pen)))


def _hora(iso: str, dt: timedelta = timedelta()) -> str:
    return (datetime.fromisoformat(iso) + dt).isoformat(timespec="minutes")


def ventanas(summary: dict, a: dict, ahora: datetime | None = None, top: int = 5) -> dict:
    """Franjas de los próximos días en que se cumplen todos los límites de la actividad `a` (dict como lo guarda limpiar())."""
    ahora = ahora or datetime.now(timezone.utc)
    off = timedelta(seconds=summary.get("utc_offset_s") or 0)
    lim, filas = a["limites"], []
    for i, s in enumerate(summary.get("steps") or []):
        local = datetime.fromisoformat(s["time"])
        if local.replace(tzinfo=timezone.utc) - off + timedelta(hours=PASO_H) <= ahora:
            continue                                                            # ya ha pasado
        t = tramo(summary, i)
        ok_franja = _en_franja(local.hour, a["desde"], a["hasta"]) and local.weekday() in a["dias"]
        f = fallos(t, lim)
        filas.append({"time": s["time"], "franja": ok_franja, "fallos": f, "t": t})
    grupos, run = [], []
    for r in filas + [None]:
        if r is not None and r["franja"] and not r["fallos"]:
            run.append(r)
        elif run:
            grupos.append(run)
            run = []
    out = []
    for g in grupos:
        horas = len(g) * PASO_H
        if horas < a["duracion_h"]:
            continue
        temps = [x["t"]["temp_c"] for x in g if x["t"]["temp_c"] is not None]
        rachas = [x["t"]["racha_kmh"] for x in g if x["t"]["racha_kmh"] is not None]
        probs = [x["t"]["prob_lluvia_pct"] for x in g if x["t"]["prob_lluvia_pct"] is not None]
        conf = [x["t"]["confianza"] for x in g if x["t"]["confianza"]]
        local = datetime.fromisoformat(g[0]["time"])
        out.append({"desde": _hora(g[0]["time"]), "hasta": _hora(g[-1]["time"], timedelta(hours=PASO_H)), "horas": horas, "dia": DIAS[local.weekday()],
                    "desde_utc": (local.replace(tzinfo=timezone.utc) - off).isoformat(),
                    "holgura": round(sum(holgura(x["t"], lim) for x in g) / len(g)),
                    "temp_c": [round(min(temps)), round(max(temps))] if temps else None, "racha_max_kmh": max(rachas) if rachas else None,
                    "prob_lluvia_max_pct": max(probs) if probs else None, "lluvia_mm": round(sum(x["t"]["lluvia_mm"] for x in g), 1),
                    "confianza": min(conf, key=["baja", "media", "alta"].index) if conf and all(c in ("baja", "media", "alta") for c in conf) else (conf[0] if conf else None)})
    proxima = out[0] if out else None
    mejores = sorted(out, key=lambda w: (-w["horas"] * (50 + w["holgura"]), w["desde"]))[:top]
    en_franja = [r for r in filas if r["franja"]]
    casi = None
    if not out and en_franja:                     # nada cumple: lo que menos falla, para decir qué lo impide
        r = min(en_franja, key=lambda x: (len(x["fallos"]), x["time"]))
        casi = {"cuando": _hora(r["time"]), "fallos": r["fallos"]}
    ahora_f = filas[0] if filas else None
    return {"ventanas": mejores, "proxima": proxima, "total": len(out),
            "ahora": {"en_franja": ahora_f["franja"], "cumple": ahora_f["franja"] and not ahora_f["fallos"], "fallos": ahora_f["fallos"]} if ahora_f else None,
            "casi": casi, "frase": frase(a, proxima, casi), "modelos": len(summary.get("models") or []),
            "criterio": "Tramos de 3 h de la media de modelos en tu franja y tus días, con todos tus límites; % de modelos con lluvia ≥ 0,2 mm."}


def frase(a: dict, w: dict | None, casi: dict | None) -> str:
    if w:
        return (f"{a['nombre']}: {w['dia']} de {w['desde'][11:16]} a {w['hasta'][11:16]}"
                + (f", {w['temp_c'][0]}–{w['temp_c'][1]} °C" if w.get("temp_c") else "") + (f", rachas hasta {w['racha_max_kmh']} km/h" if w.get("racha_max_kmh") is not None else "") + ".")
    if casi:
        return f"{a['nombre']}: ninguna franja cumple todos tus límites en 5 días. Lo que más se acerca falla por " + ", ".join(casi["fallos"]) + "."
    return f"{a['nombre']}: ninguna franja de tu horario en los próximos 5 días."


# ---------- guardado ----------
def _vista(r: dict, avisar: bool = False) -> dict:
    return {"id": r["id"], "nombre": r["nombre"], "icono": r["icono"], "base": r["base"], "limites": r["limites"], "desde": r["desde"], "hasta": r["hasta"],
            "dias": r["dias"], "duracion_h": r["duracion_h"], "lugar": r["lugar"], "avisar": avisar}


def _avisos(con, sub: str) -> set[int]:
    return {f["aid"] for f in con.execute("SELECT (params->>'actividad_id')::bigint AS aid FROM alertas WHERE sub = %s AND tipo = 'actividad'", [sub]).fetchall()}


def de(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        av = _avisos(con, sub)
        return [_vista(r, r["id"] in av) for r in con.execute("SELECT * FROM actividades WHERE sub = %s ORDER BY id", [sub]).fetchall()]


def una(sub: str, aid: int) -> dict | None:
    with db.pool().connection() as con:
        r = con.execute("SELECT * FROM actividades WHERE id = %s AND sub = %s", [aid, sub]).fetchone()
        return _vista(r, aid in _avisos(con, sub)) if r else None


def _poner_aviso(con, sub: str, r: dict, avisar: bool) -> None:
    from .alertas import MAX_ALERTAS
    previa = con.execute("SELECT id FROM alertas WHERE sub = %s AND tipo = 'actividad' AND (params->>'actividad_id')::bigint = %s", [sub, r["id"]]).fetchone()
    if avisar and not previa:
        if not r["lugar"]:
            raise HTTPException(422, "Para avisarte, la actividad necesita su lugar")
        if con.execute("SELECT count(*) AS n FROM alertas WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_ALERTAS:
            raise HTTPException(409, f"Máximo {MAX_ALERTAS} alertas; borra alguna antes")
        con.execute("INSERT INTO alertas (sub, tipo, nombre, params) VALUES (%s, 'actividad', %s, %s)", [sub, r["nombre"][:80], json.dumps({"actividad_id": r["id"]})])
    elif not avisar and previa:
        con.execute("DELETE FROM alertas WHERE id = %s", [previa["id"]])


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM actividades WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    return de(sub)


# ---------- API ----------
async def _resumen(request: Request, lat: float, lon: float) -> dict:
    from .main import get_summary
    try:
        return await get_summary(request.app.state.http, lat, lon)
    except httpx.HTTPError as e:
        raise HTTPException(502, "Fuente de modelos no disponible") from e


def _donde(a: dict, lat: float | None, lon: float | None) -> tuple[float, float, str | None]:
    if lat is not None and lon is not None:
        return lat, lon, None
    if a.get("lugar"):
        return a["lugar"]["lat"], a["lugar"]["lon"], a["lugar"].get("nombre")
    raise HTTPException(422, "Indica el lugar (lat y lon) o guárdalo en la actividad")


@router.get("/api/actividades")
def lista(request: Request):
    """Tus actividades (con sus límites, franja, días y lugar) y las plantillas para crear una nueva."""
    sub = current(request)["sub"]
    return {"actividades": de(sub), "plantillas": plantillas(), "maximo": MAX_ACTIVIDADES}


@router.get("/api/actividades/plantillas")
def lista_plantillas():
    """Plantillas (senderismo, ciclismo, dron, colada, estrellas, playa) con sus límites de partida. No hace falta cuenta."""
    return {"plantillas": plantillas()}


@router.post("/api/actividades", status_code=201)
def crear(request: Request, b: ActividadIn):
    """Guarda una actividad con tus límites. `avisar` (necesita `lugar`) crea una alerta que te avisa cuando se abre una franja."""
    sub = current(request)["sub"]
    d = limpiar(b)
    with db.pool().connection() as con:
        with con.transaction():
            if con.execute("SELECT count(*) AS n FROM actividades WHERE sub = %s", [sub]).fetchone()["n"] >= MAX_ACTIVIDADES:
                raise HTTPException(409, f"Máximo {MAX_ACTIVIDADES} actividades; borra alguna antes")
            r = con.execute("INSERT INTO actividades (sub, nombre, icono, base, limites, desde, hasta, dias, duracion_h, lugar) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *",
                            [sub, d["nombre"], d["icono"], d["base"], json.dumps(d["limites"]), d["desde"], d["hasta"], d["dias"], d["duracion_h"],
                             json.dumps(d["lugar"]) if d["lugar"] else None]).fetchone()
            if b.avisar:
                _poner_aviso(con, sub, r, True)
    return _vista(r, b.avisar)


@router.patch("/api/actividades/{aid}")
def cambiar(request: Request, aid: int, b: ActividadPatch):
    """Cambia lo que se indique (límites enteros, franja, días, duración, lugar, avisar)."""
    sub = current(request)["sub"]
    a = una(sub, aid)
    if not a:
        raise HTTPException(404, "No existe esa actividad")
    nuevo = ActividadIn(nombre=b.nombre or a["nombre"], icono=b.icono if b.icono is not None else a["icono"], limites=b.limites or Limites(**a["limites"]),
                        desde=a["desde"] if b.desde is None else b.desde, hasta=a["hasta"] if b.hasta is None else b.hasta, dias=b.dias or a["dias"],
                        duracion_h=b.duracion_h or a["duracion_h"], lugar=None if b.quitar_lugar else (b.lugar or (Lugar(**a["lugar"]) if a["lugar"] else None)))
    d = limpiar(nuevo)
    d["base"] = a["base"]
    avisar = a["avisar"] if b.avisar is None else b.avisar
    if d["lugar"] is None:
        avisar = False
    with db.pool().connection() as con:
        with con.transaction():
            r = con.execute("UPDATE actividades SET nombre=%s, icono=%s, limites=%s, desde=%s, hasta=%s, dias=%s, duracion_h=%s, lugar=%s WHERE id=%s AND sub=%s RETURNING *",
                            [d["nombre"], d["icono"], json.dumps(d["limites"]), d["desde"], d["hasta"], d["dias"], d["duracion_h"],
                             json.dumps(d["lugar"]) if d["lugar"] else None, aid, sub]).fetchone()
            _poner_aviso(con, sub, r, avisar)
            con.execute("UPDATE alertas SET nombre = %s WHERE sub = %s AND tipo = 'actividad' AND (params->>'actividad_id')::bigint = %s", [d["nombre"][:80], sub, aid])
    return _vista(r, avisar)


@router.delete("/api/actividades/{aid}")
def borrar(request: Request, aid: int):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        with con.transaction():
            n = con.execute("DELETE FROM actividades WHERE id = %s AND sub = %s", [aid, sub]).rowcount
            con.execute("DELETE FROM alertas WHERE sub = %s AND tipo = 'actividad' AND (params->>'actividad_id')::bigint = %s", [sub, aid])
    if not n:
        raise HTTPException(404, "No existe esa actividad")
    return {"ok": True}


@router.get("/api/actividades/mejor")
async def mejor(request: Request, lat: float | None = Query(None, ge=-90, le=90), lon: float | None = Query(None, ge=-180, le=180)):
    """La próxima franja buena de cada una de tus actividades (en su lugar o, si no tiene, en lat/lon), por orden de llegada."""
    from .main import limit
    sub = current(request)["sub"]
    limit(request, "point")
    acts = await asyncio.to_thread(de, sub)
    sitios: dict[tuple, Any] = {}
    filas = []
    for a in acts:
        if not a.get("lugar") and (lat is None or lon is None):
            filas.append((a, None, None))
            continue
        la, lo, nom = _donde(a, None if a.get("lugar") else lat, None if a.get("lugar") else lon)
        sitios.setdefault((round(la, 2), round(lo, 2)), None)
        filas.append((a, (round(la, 2), round(lo, 2)), nom))
    from .main import get_summary
    res = await asyncio.gather(*(get_summary(request.app.state.http, la, lo) for la, lo in sitios), return_exceptions=True)
    sitios = dict(zip(sitios, res))
    out = []
    for a, k, nom in filas:
        base = {"id": a["id"], "nombre": a["nombre"], "icono": a["icono"], "lugar": nom, "avisar": a["avisar"]}
        if k is None:
            out.append({**base, "disponible": False, "motivo": "Sin lugar: guárdale uno o pide con lat y lon"})
        elif isinstance(sitios[k], Exception):
            out.append({**base, "disponible": False, "motivo": "Fuente de modelos no disponible"})
        else:
            v = ventanas(sitios[k], a)
            out.append({**base, "disponible": True, "proxima": v["proxima"], "total": v["total"], "casi": v["casi"], "ahora": v["ahora"], "frase": v["frase"]})
    out.sort(key=lambda x: ((x.get("proxima") or {}).get("desde_utc") or "9999", x["nombre"]))
    return {"actividades": out}


@router.get("/api/actividades/{aid}/ventanas")
async def ventanas_de(request: Request, aid: int, lat: float | None = Query(None, ge=-90, le=90), lon: float | None = Query(None, ge=-180, le=180)):
    """Las mejores franjas de los próximos 5 días para una de tus actividades (en su lugar guardado o en lat/lon)."""
    from .main import limit
    sub = current(request)["sub"]
    limit(request, "point")
    a = await asyncio.to_thread(una, sub, aid)
    if not a:
        raise HTTPException(404, "No existe esa actividad")
    la, lo, nom = _donde(a, lat, lon)
    return {"actividad": a, "lugar": {"lat": round(la, 3), "lon": round(lo, 3), "nombre": nom}, **ventanas(await _resumen(request, la, lo), a)}


@router.post("/api/actividades/probar")
async def probar(request: Request, b: ProbarIn):
    """Prueba unos límites sin guardarlos (el editor de la app o sin cuenta): las franjas en ese lugar."""
    from .main import limit
    limit(request, "point")
    d = limpiar(b.actividad)
    return {"actividad": d, **ventanas(await _resumen(request, b.lat, b.lon), d)}
