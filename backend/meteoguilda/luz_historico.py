"""Histórico del precio de la luz (PVPC) para verlo de un vistazo (dic-2026).

- Últimos días (hasta 30) hora a hora de Red Eléctrica, en una sola descarga compartida (caché 6 h), más hoy y mañana de la caché de
  energia.precios: mapa de calor día × hora, media de cada hora, las horas que suelen ser más baratas y cómo va hoy (y mañana) frente
  a la media del periodo.
- Solo término de energía del PVPC (sin impuestos ni potencia), como el resto de la luz."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from . import energia

TTL_S = 6 * 3600
MAX_DIAS = 30                       # Red Eléctrica no da más de 744 horas por petición (31 días justos ya fallan)
_cache: dict = {"t": 0.0, "desde": None, "lista": None}
DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


async def pasado(http: httpx.AsyncClient, dias: int = MAX_DIAS) -> list[dict] | None:
    """PVPC de los últimos `dias` días completos (sin hoy), [{utc, eur_kwh}]. Una descarga de 30 días sirve para todos."""
    hoy = datetime.now(timezone(timedelta(hours=1))).date()
    desde = hoy - timedelta(days=MAX_DIAS)
    if _cache["lista"] is not None and _cache["desde"] == desde and time.time() - _cache["t"] < TTL_S:
        return _cache["lista"]
    try:
        r = await http.get(energia.REE_URL, params={"start_date": f"{desde}T00:00", "end_date": f"{hoy - timedelta(days=1)}T23:59", "time_trunc": "hour"},
                           timeout=30, headers={"Accept": "application/json"})
        r.raise_for_status()
        lista = energia.leer_ree(r.json())
    except (httpx.HTTPError, ValueError):
        return _cache["lista"]
    if lista:
        _cache.update(t=time.time(), desde=desde, lista=lista)
    return lista or _cache["lista"]


def mapa_calor(lista: list[dict], ahora: datetime, dias: int = 7) -> dict:
    """Días × 24 horas (hora peninsular) con media, mínimo y máximo de cada día; media de cada hora en el periodo (sin hoy ni mañana),
    las 3 horas habitualmente más baratas y más caras, y hoy/mañana frente a esa media."""
    tz = energia._madrid(ahora)
    hoy = ahora.astimezone(tz).strftime("%Y-%m-%d")
    por_dia: dict[str, list[float | None]] = {}
    for p in lista:
        loc = datetime.strptime(p["utc"], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(tz)
        por_dia.setdefault(loc.strftime("%Y-%m-%d"), [None] * 24)[loc.hour] = p["eur_kwh"]
    fechas = sorted(por_dia)
    pasados = [f for f in fechas if f < hoy][-dias:]
    futuros = [f for f in fechas if f >= hoy][:2]
    out_dias = []
    for f in pasados + futuros:
        hs = por_dia[f]
        v = [x for x in hs if x is not None]
        d = datetime.strptime(f, "%Y-%m-%d")
        out_dias.append({"fecha": f, "dia_semana": DIAS_SEMANA[d.weekday()], "es_hoy": f == hoy, "es_futuro": f > hoy,
                         "horas": hs, "media": round(sum(v) / len(v), 4) if v else None, "min": min(v) if v else None, "max": max(v) if v else None})
    media_hora: list[float | None] = []
    for h in range(24):
        v = [por_dia[f][h] for f in pasados if por_dia[f][h] is not None]
        media_hora.append(round(sum(v) / len(v), 4) if v else None)
    con = [(h, m) for h, m in enumerate(media_hora) if m is not None]
    baratas = [h for h, _ in sorted(con, key=lambda x: x[1])[:3]]
    caras = [h for h, _ in sorted(con, key=lambda x: -x[1])[:3]]
    medias = [d["media"] for d in out_dias if not d["es_hoy"] and not d["es_futuro"] and d["media"] is not None]
    media_periodo = round(sum(medias) / len(medias), 4) if medias else None
    comp = {}
    for d in out_dias:
        if (d["es_hoy"] or d["es_futuro"]) and d["media"] is not None and media_periodo:
            comp["hoy" if d["es_hoy"] else "manana"] = round(100 * (d["media"] - media_periodo) / media_periodo)
    return {"dias": out_dias, "media_por_hora": media_hora, "media_periodo_eur_kwh": media_periodo, "horas_baratas": sorted(baratas),
            "horas_caras": sorted(caras), "frente_a_media_pct": comp, "n_dias": len(pasados), "frase": frase(comp, baratas, len(pasados))}


def frase(comp: dict, baratas: list[int], n: int) -> str:
    partes = []
    for k, nombre in (("hoy", "Hoy"), ("manana", "Mañana")):
        if k in comp:
            p = comp[k]
            partes.append(f"{nombre} la luz está {abs(p)} % {'más cara' if p > 0 else 'más barata'} que la media de los últimos {n} días"
                          if abs(p) >= 3 else f"{nombre} la luz está en la media de los últimos {n} días")
    if baratas:
        hs = sorted(baratas)
        partes.append("las horas que suelen salir más baratas son las " + ", ".join(f"{h:02d}" for h in hs[:-1]) + f" y las {hs[-1]:02d} h"
                      if len(hs) > 1 else f"la hora que suele salir más barata es las {hs[0]:02d} h")
    if not partes:
        return "Aún no hay histórico del precio de la luz."
    t = "; ".join(partes)
    return t[0].upper() + t[1:] + "."


# ---------- API ----------
router = APIRouter()


@router.get("/api/energia/historico")
async def historico_api(request: Request, dias: int = Query(7, ge=1, le=MAX_DIAS)):
    """Precio de la luz (PVPC) de los últimos `dias` días y de hoy y mañana hora a hora: mapa de calor día × hora, media, mínimo y máximo
    de cada día, media de cada hora, las horas que suelen ser más baratas y caras, y hoy/mañana frente a la media (%) con una frase."""
    from .main import limit
    limit(request, "point")
    http = request.app.state.http
    viejo = await pasado(http)
    nuevo = await energia.precios(http) or []
    if not viejo and not nuevo:
        raise HTTPException(502, "Precio de Red Eléctrica no disponible ahora")
    junto = {p["utc"]: p for p in (viejo or [])} | {p["utc"]: p for p in nuevo}
    out = mapa_calor(sorted(junto.values(), key=lambda p: p["utc"]), datetime.now(timezone.utc), dias)
    return {**out, "tarifa": "PVPC 2.0TD (Red Eléctrica, apidatos.ree.es)", "unidad": "€/kWh",
            "nota": "Término de energía del PVPC, sin impuestos ni término de potencia. Horas en hora peninsular."}


# ---------- alerta «luz» (alertas.py) ----------
def _locales(lista: list[dict], tz) -> list[dict]:
    return [{"hora": datetime.strptime(p["utc"], "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).astimezone(tz).strftime("%Y-%m-%dT%H:00"),
             "eur_kwh": p["eur_kwh"]} for p in sorted(lista, key=lambda p: p["utc"])]


def _eur(x: float) -> str:
    return f"{x:.3f}".replace(".", ",")


def aviso(modo: str, umbral: float, hora_resumen: int, duracion_h: int, lista: list[dict] | None, ahora: datetime) -> dict | None:
    """Lo que toca avisar ahora para una alerta de luz (o None):
    - barata: cuando EMPIEZA el bloque de `duracion_h` horas más barato del día (de todo el día, no solo de lo que queda);
    - umbral: cuando el precio de la hora en curso baja hasta `umbral` €/kWh;
    - manana: desde `hora_resumen` (hora peninsular), en cuanto se publican los precios de mañana: mínimo, máximo y mejor bloque."""
    if not lista:
        return None
    tz = energia._madrid(ahora)
    loc = ahora.astimezone(tz)
    hoy, ya = loc.strftime("%Y-%m-%d"), loc.strftime("%Y-%m-%dT%H:00")
    hs = _locales(lista, tz)
    actual = next((x for x in hs if x["hora"] == ya), None)
    if modo == "barata":
        b = energia.bloque_mas_barato([x for x in hs if x["hora"][:10] == hoy], duracion_h, 24)
        if not b or b["desde"] != ya:
            return None
        return {"titulo": f"Empieza la luz más barata de hoy: {_eur(b['eur_kwh'])} €/kWh", "valor": b["eur_kwh"],
                "cuerpo": f"De {b['desde'][11:16]} a {b['hasta'][11:16]} de media a {_eur(b['eur_kwh'])} €/kWh: buen momento para la lavadora, "
                          "el lavavajillas, el termo o cargar el coche."}
    if modo == "umbral":
        if not actual or actual["eur_kwh"] > umbral:
            return None
        sig = [x for x in hs if x["hora"] > ya and x["hora"][:10] == hoy]
        dura = next((x["hora"][11:16] for x in sig if x["eur_kwh"] > umbral), None)
        return {"titulo": f"La luz está a {_eur(actual['eur_kwh'])} €/kWh", "valor": actual["eur_kwh"],
                "cuerpo": f"Por debajo de tu umbral de {_eur(umbral)} €/kWh" + (f" hasta las {dura}." if dura else " el resto del día.")}
    if modo == "manana":
        if loc.hour < hora_resumen:
            return None
        manana = (loc + timedelta(days=1)).strftime("%Y-%m-%d")
        mh = [x for x in hs if x["hora"][:10] == manana]
        if len(mh) < 20:
            return None
        mn, mx = min(mh, key=lambda x: x["eur_kwh"]), max(mh, key=lambda x: x["eur_kwh"])
        b = energia.bloque_mas_barato(mh, duracion_h, 24)
        media = sum(x["eur_kwh"] for x in mh) / len(mh)
        t = f"Mañana: la más barata a las {mn['hora'][11:16]} ({_eur(mn['eur_kwh'])} €/kWh), la más cara a las {mx['hora'][11:16]} ({_eur(mx['eur_kwh'])})."
        if b:
            t += f" Mejor bloque de {duracion_h} h: de {b['desde'][11:16]} a {b['hasta'][11:16]}."
        return {"titulo": f"Luz de mañana: media {_eur(media)} €/kWh", "cuerpo": t, "valor": round(media, 4)}
    return None
