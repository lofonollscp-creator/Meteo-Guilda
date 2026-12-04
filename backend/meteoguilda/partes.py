"""Parte de salida para el grupo: una página que se comparte por enlace (sin cuenta) con la ruta, el tiempo a la hora de paso por tramos,
los avisos oficiales que la tocan, la luz que queda, la hora límite para darse la vuelta, el equipo y un plan B.

Todo sale de reglas sobre los mismos datos que el planificador (routing.plan + salidas.analizar): no usa IA ni gasta cuota de IA.
El enlace lleva un token aleatorio de 128 bits y caduca a los CADUCA_DIAS días (se borra solo). Ojo: quien tenga el enlace ve la ruta;
la app lo avisa antes de compartir. Caddy deja pasar /api/parte/* sin sesión (deploy/Caddyfile), como las descargas firmadas."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import astro, db, routing, rutas_guardadas, salidas
from . import avisos as avisos_mod

log = logging.getLogger("meteoguilda.partes")
router = APIRouter()
CADUCA_DIAS = 7
MAX_POR_DIA = 30


class Punto(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


class ParteIn(BaseModel):
    ruta_id: int | None = None
    waypoints: list[Punto] = Field(default_factory=list, max_length=10)
    gpx: str | None = Field(None, max_length=3_000_000)
    modo: Literal["foot", "car"] = "foot"
    salida: datetime | None = None
    titulo: str | None = Field(None, max_length=80)
    grupo: str | None = Field(None, max_length=80)             # «Club Excursionista…», «Los del sábado»
    plan_b: str | None = Field(None, max_length=400)           # texto libre de quien organiza
    notas: str | None = Field(None, max_length=600)
    zona: str = Field("Europe/Madrid", max_length=60)


def _zona(z: str) -> ZoneInfo:
    try:
        return ZoneInfo(z)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Europe/Madrid")


DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _dia(t: datetime, tz: ZoneInfo) -> str:
    d = t.astimezone(tz)
    return f"{DIAS[d.weekday()]} {d:%d/%m}"


def _hhmm(t: datetime | None, tz: ZoneInfo) -> str | None:
    return t.astimezone(tz).strftime("%H:%M") if t else None


def _t(iso: str | None) -> datetime | None:
    if not iso:
        return None
    t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def hora_limite(salida: datetime, duracion_min: float, ocaso: datetime | None) -> tuple[datetime, str]:
    """Hora a la que conviene haber pasado la mitad del recorrido; si no, dar la vuelta. Es la más temprana de:
    la salida + 60 % del tiempo previsto (un 20 % de margen sobre la mitad) y, si hay ocaso, la que deja volver con luz y 30 min de margen."""
    por_tiempo = salida + timedelta(minutes=duracion_min * 0.6)
    motivo = "60 % del tiempo previsto: si a esa hora no has hecho la mitad, vas más lento de lo calculado"
    if ocaso:
        por_luz = ocaso - timedelta(minutes=duracion_min * 0.5 + 30)
        if por_luz < por_tiempo:
            return por_luz, "para terminar con luz (ocaso − la mitad del tiempo previsto − 30 min)"
    return por_tiempo, motivo


def construir(res: dict, analisis: dict, avisos_lista: list[dict] | None, b: ParteIn, nombre_ruta: str | None, ahora: datetime) -> dict:
    """El parte (JSON) a partir del resultado de routing.plan y salidas.analizar. Puro: sin red ni base de datos."""
    tz = _zona(b.zona)
    salida = _t(res.get("salida")) or ahora
    llegada = salida + timedelta(minutes=res.get("duracion_min") or 0)
    muestras = res.get("muestras") or []
    fin = muestras[-1] if muestras else None
    ocaso = None
    if fin:
        _, _, ocaso = astro.sun_event(fin["lat"], fin["lon"], llegada.astimezone(tz).date())
    limite, motivo_limite = hora_limite(salida, res.get("duracion_min") or 0, ocaso)
    # avisos oficiales que tocan algún punto del recorrido (sin repetir)
    avisos, vistos = [], set()
    if avisos_lista is not None:
        for m in muestras:
            for a in avisos_mod.para_punto(avisos_lista, m["lat"], m["lon"])["avisos"]:
                k = (a.get("evento"), a.get("nivel"), a.get("zona"))
                if k not in vistos:
                    vistos.add(k)
                    avisos.append({k2: a.get(k2) for k2 in ("evento", "nivel", "color", "zona", "desde", "hasta")})
    tabla = [{"hora": _hhmm(_t(m.get("t")), tz), "km": m.get("d_km"), "cota_m": m.get("ele"), "nivel": m.get("nivel"),
              "texto": salidas.TEXTO[m["nivel"]] if m.get("nivel") is not None else None, "motivos": (m.get("motivos") or [])[:3],
              **({k: (m.get("meteo") or {}).get(k) for k in ("temp_c", "viento_kmh", "racha_kmh", "lluvia_mm", "nieve_cm", "isocero_m")})} for m in muestras]
    otras = [w for w in (res.get("ventanas") or []) if abs((_t(w["salida"]) - salida).total_seconds()) > 3 * 3600]
    alt = min(otras, key=lambda w: (w["nivel"], w["puntuacion"])) if otras else None
    plan_b = {"texto": (b.plan_b or "").strip() or None,
              "otra_hora": {"salida": _hhmm(_t(alt["salida"]), tz), "dia": _dia(_t(alt["salida"]), tz),
                            "texto": salidas.TEXTO[alt["nivel"]]} if alt else None}
    margen_luz = round((ocaso - llegada).total_seconds() / 60) if ocaso else None
    return {
        "titulo": (b.titulo or "").strip() or nombre_ruta or "Salida", "grupo": (b.grupo or "").strip() or None, "notas": (b.notas or "").strip() or None,
        "creado": ahora.isoformat(), "zona": str(tz.key),
        "salida": salida.isoformat(), "salida_hhmm": _hhmm(salida, tz), "dia": _dia(salida, tz),
        "llegada_hhmm": _hhmm(llegada, tz), "ocaso_hhmm": _hhmm(ocaso, tz), "margen_luz_min": margen_luz,
        "hora_limite": _hhmm(limite, tz), "hora_limite_motivo": motivo_limite,
        "modo": res.get("modo"), "distancia_km": res.get("distancia_km"), "duracion_min": res.get("duracion_min"),
        "ascenso_m": res.get("ascenso_m"), "descenso_m": res.get("descenso_m"),
        "nivel": analisis.get("nivel"), "nivel_texto": analisis.get("texto") or res.get("nivel_texto"),
        "tramos_criticos": analisis.get("tramos_criticos") or [], "equipo": analisis.get("equipo") or [],
        "tabla": tabla, "avisos": avisos, "avisos_disponibles": avisos_lista is not None, "plan_b": plan_b,
        "geometria": res.get("geometria") or [],
        "nota": "Previsión por reglas sobre la media de modelos a la hora de paso. No sustituye a los avisos oficiales ni a vuestro criterio en el terreno.",
    }


def _sub(request: Request) -> str | None:
    """La persona si hay sesión (o el MCP actúa en su nombre); None si no: el parte sin cuenta también se puede crear (sin ruta guardada)."""
    from .account import current
    try:
        return current(request)["sub"]
    except HTTPException:
        return None


async def calcular(http: httpx.AsyncClient, b: ParteIn, sub: str | None, ahora: datetime | None = None) -> dict:
    """Calcula el parte (sin guardarlo). ValueError con un texto claro si no se puede."""
    ahora = ahora or datetime.now(timezone.utc)
    wps, traza, modo, nombre = [(p.lat, p.lon) for p in b.waypoints], None, b.modo, None
    if b.ruta_id is not None:
        r = await asyncio.to_thread(rutas_guardadas.una, sub, b.ruta_id) if sub else None
        if not r:
            raise LookupError("No existe esa ruta guardada")
        wps, traza, nombre = [(w["lat"], w["lon"]) for w in r["waypoints"]], r.get("traza"), r["nombre"]
        modo = "car" if r["modo"] == "car" else "foot"
    dep = b.salida if b.salida is None or b.salida.tzinfo else b.salida.replace(tzinfo=timezone.utc)
    res = await routing.plan(http, waypoints=wps, gpx=b.gpx, mode=modo, depart=dep, coords=traza)
    analisis = salidas.analizar(res, "monte" if modo == "foot" else "carretera")
    try:
        lista = await avisos_mod.todos(http)
    except Exception as e:  # noqa: BLE001  (sin avisos el parte sale igual, diciéndolo)
        log.warning("parte: avisos: %s", e)
        lista = None
    return construir(res, analisis, lista, b, nombre, ahora)


def guardar(parte: dict, sub: str | None) -> str:
    token = secrets.token_urlsafe(16)
    with db.pool().connection() as con:
        con.execute("DELETE FROM partes WHERE caduca < now()")
        if sub and con.execute("SELECT count(*) AS n FROM partes WHERE sub = %s AND creado > now() - interval '1 day'", [sub]).fetchone()["n"] >= MAX_POR_DIA:
            raise HTTPException(429, f"Máximo {MAX_POR_DIA} partes al día")
        con.execute("INSERT INTO partes (token, sub, datos, caduca) VALUES (%s,%s,%s,%s)",
                    [token, sub, json.dumps(parte, ensure_ascii=False), datetime.now(timezone.utc) + timedelta(days=CADUCA_DIAS)])
    return token


def enlace(token: str) -> str:
    return f"{os.environ.get('MG_PUBLIC_URL', '').rstrip('/')}/api/parte/{token}"


async def crear(http: httpx.AsyncClient, b: ParteIn, sub: str | None) -> dict:
    try:
        parte = await calcular(http, b, sub)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    except (httpx.HTTPError, RuntimeError) as e:
        raise HTTPException(502, f"No se pudo calcular el parte: {e}") from e
    token = await asyncio.to_thread(guardar, parte, sub)
    return {"token": token, "enlace": enlace(token), "caduca_en_dias": CADUCA_DIAS, "parte": parte}


@router.post("/api/partes", status_code=201)
async def nuevo(request: Request, b: ParteIn):
    """Crea un parte de salida y devuelve su enlace para compartir (público, caduca en 7 días). Ruta por `ruta_id` (tuya), `waypoints` o `gpx`."""
    from .main import limit
    limit(request, "route")
    return await crear(request.app.state.http, b, _sub(request))


def leer(token: str) -> dict | None:
    if not token or len(token) > 40:
        return None
    with db.pool().connection() as con:
        f = con.execute("SELECT datos FROM partes WHERE token = %s AND caduca > now()", [token]).fetchone()
    return f["datos"] if f else None


@router.get("/api/parte/{token}")
def ver(token: str, formato: Literal["html", "json"] = Query("html")):
    """El parte por su enlace (sin sesión): página para leer o imprimir, o `?formato=json`. 404 si no existe o ha caducado."""
    p = leer(token)
    if not p:
        raise HTTPException(404, "Ese parte no existe o ha caducado (duran 7 días)")
    if formato == "json":
        return p
    return HTMLResponse(pagina(p), headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex",
                                            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; frame-ancestors 'none'"})


@router.get("/api/partes")
def mios(request: Request):
    """Tus partes vigentes (los que creaste con sesión), con su enlace."""
    from .account import current
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        filas = con.execute("SELECT token, datos, creado, caduca FROM partes WHERE sub = %s AND caduca > now() ORDER BY creado DESC LIMIT 30", [sub]).fetchall()
    return {"partes": [{"token": f["token"], "enlace": enlace(f["token"]), "titulo": f["datos"].get("titulo"), "dia": f["datos"].get("dia"),
                        "salida": f["datos"].get("salida_hhmm"), "nivel_texto": f["datos"].get("nivel_texto"), "caduca": f["caduca"].isoformat()} for f in filas]}


@router.delete("/api/parte/{token}")
def borrar(request: Request, token: str):
    """Anula un parte tuyo antes de que caduque (el enlace deja de funcionar)."""
    from .account import current
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM partes WHERE token = %s AND sub = %s", [token, sub]).rowcount:
            raise HTTPException(404, "Ese parte no existe o ha caducado (duran 7 días)")
    return {"ok": True}


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM partes WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        return [{"titulo": f["datos"].get("titulo"), "creado": f["creado"].isoformat(), "caduca": f["caduca"].isoformat()}
                for f in con.execute("SELECT datos, creado, caduca FROM partes WHERE sub = %s ORDER BY creado", [sub]).fetchall()]


# ---------- página ----------
COLORES = {0: ("#E7F6EC", "#14683A"), 1: ("#FFF4DB", "#8A5A00"), 2: ("#FDE8E8", "#A42121")}


def _svg(geo: list[list[float]], w: int = 520, h: int = 220) -> str:
    """Silueta del recorrido (sin mapa de fondo, para no depender de teselas externas)."""
    if len(geo) < 2:
        return ""
    xs, ys = [p[0] for p in geo], [p[1] for p in geo]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    k = min((w - 20) / max(x1 - x0, 1e-6), (h - 20) / max(y1 - y0, 1e-6))
    pts = " ".join(f"{10 + (x - x0) * k:.1f},{h - 10 - (y - y0) * k:.1f}" for x, y in geo)
    a, z = pts.split(" ")[0].split(","), pts.split(" ")[-1].split(",")
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Silueta del recorrido"><polyline points="{pts}" fill="none" stroke="#4338CA" '
            f'stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/><circle cx="{a[0]}" cy="{a[1]}" r="6" fill="#14683A"/>'
            f'<circle cx="{z[0]}" cy="{z[1]}" r="6" fill="#A42121"/></svg>')


def pagina(p: dict) -> str:
    e = lambda v: html.escape(str(v)) if v is not None else "—"  # noqa: E731
    bg, fg = COLORES.get(p.get("nivel") or 0, COLORES[0])
    filas = "".join(
        f"<tr><td>{e(r['hora'])}</td><td>{e(r['km'])}</td><td>{e(r['cota_m'])}</td><td>{e(r['temp_c'])}°</td><td>{e(r['viento_kmh'])}/{e(r['racha_kmh'])}</td>"
        f"<td>{e(r['lluvia_mm'])}</td><td style='color:{COLORES.get(r['nivel'] or 0, COLORES[0])[1]}'>{e(r['texto'])}"
        f"{'<br><small>' + e(', '.join(r['motivos'])) + '</small>' if r['motivos'] else ''}</td></tr>" for r in p.get("tabla", []))
    avisos = "".join(f"<li><b>Aviso {e(a['color'])}</b>: {e(a['evento'])} · {e(a['zona'])}</li>" for a in p.get("avisos", [])) or \
        ("<li>Sin avisos oficiales en el recorrido.</li>" if p.get("avisos_disponibles") else "<li>No se han podido consultar los avisos oficiales: míralos antes de salir.</li>")
    equipo = "".join(f"<li>{e(x)}</li>" for x in p.get("equipo", []))
    criticos = "".join(f"<li>{e(x)}</li>" for x in p.get("tramos_criticos", []))
    pb = p.get("plan_b") or {}
    plan_b = (f"<p>{e(pb['texto'])}</p>" if pb.get("texto") else "") + \
        (f"<p>Mejor otra hora según la previsión: {e(pb['otra_hora']['dia'])} a las {e(pb['otra_hora']['salida'])} ({e(pb['otra_hora']['texto'])}).</p>" if pb.get("otra_hora") else "")
    luz = f"Ocaso {e(p['ocaso_hhmm'])}" + (f" · margen {e(p['margen_luz_min'])} min" if p.get("margen_luz_min") is not None else "") if p.get("ocaso_hhmm") else ""
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Parte: {e(p.get('titulo'))}</title><style>
body{{font:16px/1.45 -apple-system,system-ui,sans-serif;color:#15172A;background:#F7F7F4;margin:0}}main{{max-width:720px;margin:0 auto;padding:20px}}
h1{{font-size:26px;margin:4px 0}}.sub{{color:#5B5F73}}.card{{background:#fff;border:1px solid #E4E4DE;border-radius:16px;padding:16px;margin:14px 0}}
.estado{{background:{bg};color:{fg};border-radius:12px;padding:12px 14px;font-weight:600}}.kpis{{display:flex;flex-wrap:wrap;gap:14px}}.kpis div{{min-width:110px}}
.kpis b{{display:block;font-size:20px}}table{{width:100%;border-collapse:collapse;font-size:14px}}th,td{{text-align:left;padding:6px 4px;border-bottom:1px solid #EEE;vertical-align:top}}
.limite{{font-size:20px;font-weight:700;color:#4338CA}}small{{color:#5B5F73}}footer{{color:#80849A;font-size:12px;margin:20px 0}}@media print{{body{{background:#fff}}.card{{break-inside:avoid}}}}
</style></head><body><main>
<p class="sub">Parte de salida{(' · ' + e(p['grupo'])) if p.get('grupo') else ''} · Météo Guilda</p>
<h1>{e(p.get('titulo'))}</h1><p class="sub">{e(p.get('dia'))} · salida {e(p.get('salida_hhmm'))} · llegada ≈ {e(p.get('llegada_hhmm'))}</p>
<div class="estado">{e(p.get('nivel_texto'))}</div>
<div class="card kpis"><div><small>Distancia</small><b>{e(p.get('distancia_km'))} km</b></div><div><small>Tiempo</small><b>{e(round((p.get('duracion_min') or 0) / 60, 1))} h</b></div>
<div><small>Desnivel</small><b>+{e(p.get('ascenso_m'))} / −{e(p.get('descenso_m'))} m</b></div><div><small>Luz</small><b>{luz or '—'}</b></div></div>
<div class="card"><small>Hora límite para darse la vuelta</small><div class="limite">{e(p.get('hora_limite'))}</div><small>{e(p.get('hora_limite_motivo'))}</small></div>
{('<div class="card"><b>Tramos a vigilar</b><ul>' + criticos + '</ul></div>') if criticos else ''}
<div class="card"><b>Avisos oficiales</b><ul>{avisos}</ul></div>
<div class="card">{_svg(p.get('geometria') or [])}<table><tr><th>Hora</th><th>km</th><th>Cota</th><th>Temp.</th><th>Viento/racha km/h</th><th>Lluvia mm</th><th>Estado</th></tr>{filas}</table></div>
{('<div class="card"><b>Equipo</b><ul>' + equipo + '</ul></div>') if equipo else ''}
{('<div class="card"><b>Plan B</b>' + plan_b + '</div>') if plan_b else ''}
{('<div class="card"><b>Notas</b><p>' + e(p['notas']) + '</p></div>') if p.get('notas') else ''}
<footer>{e(p.get('nota'))} Creado el {e(p.get('creado', '')[:16].replace('T', ' '))} UTC; el enlace caduca a los 7 días.</footer>
</main></body></html>"""
