"""Rendimiento del servicio y de la app (fase 0 de la mejora de rendimiento).

- Servidor: un middleware mide cada petición por plantilla de ruta («/api/diario/{sid}», no cada id), añade la cabecera
  `Server-Timing: app;dur=…` y guarda en memoria las últimas muestras. Cada 15 min vuelca a la base un agregado por hora y ruta
  (n, mediana, p95, máximo) para comparar entre despliegues.
- App: la app de iPhone manda el resumen de MetricKit (arranque, bloqueos, memoria) y sus propias marcas (tiempo hasta ver datos en
  Hoy). Se guarda sin persona: solo versión, modelo de iPhone y cifras.

GET /api/rendimiento devuelve las rutas más lentas, los totales de la app y una frase en lenguaje llano.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import statistics
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .db import pool

router = APIRouter()
log = logging.getLogger("meteoguilda.rendimiento")

MUESTRAS = 400                    # por ruta, en memoria
VOLCADO_S = 900
LENTA_MS = 1500                   # una ruta con p95 por encima de esto sale como lenta
_muestras: dict[str, deque] = defaultdict(lambda: deque(maxlen=MUESTRAS))
_pendiente: dict[tuple[str, str], list[float]] = defaultdict(list)    # (hora, ruta) → duraciones sin volcar
_desde = time.time()
NO_MEDIR = ("/api/health", "/api/auth/check")


def _pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = min(len(s) - 1, max(0, round(p * (len(s) - 1))))
    return s[k]


def anotar(ruta: str, ms: float) -> None:
    _muestras[ruta].append(ms)
    hora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00Z")
    _pendiente[(hora, ruta)].append(ms)


async def medir(request: Request, call_next):
    """Middleware: mide la petición y añade Server-Timing. Solo rutas de la API con plantilla conocida."""
    t0 = time.perf_counter()
    resp = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    try:
        resp.headers["server-timing"] = f"app;dur={ms:.0f}"
        r = request.scope.get("route")
        ruta = getattr(r, "path", None)
        if ruta and ruta.startswith("/api/") and ruta not in NO_MEDIR and resp.status_code < 500:
            anotar(f"{request.method} {ruta}", ms)
    except Exception:  # noqa: BLE001  (medir nunca rompe una respuesta)
        pass
    return resp


ETAG_MAX = 3_000_000


async def etag(request: Request, call_next):
    """Middleware: ETag en las respuestas JSON de GET /api/… Si el cliente ya tiene esa versión (If-None-Match), responde 304 sin
    cuerpo: la app (URLCache) y el navegador reutilizan lo que tenían y no se vuelve a bajar. Sin Cache-Control propio, «private,
    no-cache»: siempre se revalida, nunca se sirve viejo."""
    resp = await call_next(request)
    if (request.method != "GET" or not request.url.path.startswith("/api/") or resp.status_code != 200
            or not resp.headers.get("content-type", "").startswith("application/json") or "etag" in resp.headers):
        return resp
    cuerpo = b""
    async for trozo in resp.body_iterator:
        cuerpo += trozo if isinstance(trozo, bytes) else trozo.encode()
        if len(cuerpo) > ETAG_MAX:
            break
    cab = {k: v for k, v in resp.headers.items() if k.lower() != "content-length"}
    if len(cuerpo) > ETAG_MAX:              # demasiado grande para cachear: se devuelve tal cual (resto del cuerpo incluido)
        resto = b"".join([t if isinstance(t, bytes) else t.encode() async for t in resp.body_iterator])
        return Response(cuerpo + resto, status_code=200, headers=cab)
    et = 'W/"' + hashlib.blake2b(cuerpo, digest_size=12).hexdigest() + '"'
    cab["etag"] = et
    cab.setdefault("cache-control", "private, no-cache")
    if et in [x.strip() for x in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={k: v for k, v in cab.items() if k.lower() in ("etag", "cache-control", "server-timing", "vary")})
    return Response(cuerpo, status_code=200, headers=cab)


def rutas(limite: int = 15) -> list[dict]:
    out = []
    for ruta, d in list(_muestras.items()):
        xs = list(d)
        if not xs:
            continue
        out.append({"ruta": ruta, "n": len(xs), "p50_ms": round(statistics.median(xs)), "p95_ms": round(_pct(xs, 0.95)),
                    "max_ms": round(max(xs))})
    out.sort(key=lambda r: r["p95_ms"], reverse=True)
    return out[:limite]


# ---------- volcado a la base ----------

def volcar() -> int:
    if not _pendiente:
        return 0
    lote = dict(_pendiente)
    _pendiente.clear()
    filas = [(h, r, len(xs), statistics.median(xs), _pct(xs, 0.95), max(xs)) for (h, r), xs in lote.items() if xs]
    try:
        with pool().connection() as con:
            for h, r, n, p50, p95, mx in filas:
                con.execute("""INSERT INTO rendimiento_rutas (hora, ruta, n, p50_ms, p95_ms, max_ms) VALUES (%s, %s, %s, %s, %s, %s)
                               ON CONFLICT (hora, ruta) DO UPDATE SET
                                 p50_ms = (rendimiento_rutas.p50_ms * rendimiento_rutas.n + EXCLUDED.p50_ms * EXCLUDED.n) / (rendimiento_rutas.n + EXCLUDED.n),
                                 p95_ms = GREATEST(rendimiento_rutas.p95_ms, EXCLUDED.p95_ms),
                                 max_ms = GREATEST(rendimiento_rutas.max_ms, EXCLUDED.max_ms),
                                 n = rendimiento_rutas.n + EXCLUDED.n""", [h, r, n, p50, p95, mx])
            con.execute("DELETE FROM rendimiento_rutas WHERE hora < now() - interval '90 days'")
    except Exception as e:  # noqa: BLE001
        log.warning("rendimiento: no se pudo volcar (%s)", e)
    return len(filas)


async def bucle() -> None:
    while True:
        await asyncio.sleep(VOLCADO_S)
        await asyncio.to_thread(volcar)


def historico(ruta: str | None = None, dias: int = 14) -> list[dict]:
    """Por día: mediana ponderada y p95 máximo de una ruta (o de todas juntas)."""
    sql = """SELECT date_trunc('day', hora) AS dia, sum(n) AS n, sum(p50_ms * n) / nullif(sum(n), 0) AS p50, max(p95_ms) AS p95
             FROM rendimiento_rutas WHERE hora > now() - %s * interval '1 day'""" + (" AND ruta = %s" if ruta else "") + \
          " GROUP BY 1 ORDER BY 1"
    args: list = [dias] + ([ruta] if ruta else [])
    with pool().connection() as con:
        filas = con.execute(sql, args).fetchall()
    return [{"dia": f["dia"].date().isoformat(), "n": int(f["n"]), "p50_ms": round(f["p50"] or 0), "p95_ms": round(f["p95"] or 0)} for f in filas]


# ---------- métricas de la app ----------

class MetricasApp(BaseModel):
    """Resumen que manda la app (MetricKit diario y marcas propias). Sin datos de la persona."""
    version: str = Field(max_length=20)
    build: str = Field(max_length=10)
    modelo: str | None = Field(None, max_length=40)            # «iPhone17,1»
    ios: str | None = Field(None, max_length=20)
    arranque_ms: float | None = Field(None, ge=0, le=120000)  # mediana de arranque (MetricKit)
    hoy_datos_ms: float | None = Field(None, ge=0, le=120000) # desde abrir hasta ver la previsión en Hoy
    hoy_cache: bool | None = None                              # si esos datos salieron del disco
    bloqueos_s: float | None = Field(None, ge=0, le=86400)    # tiempo con la interfaz bloqueada (MetricKit hang time)
    memoria_mb: float | None = Field(None, ge=0, le=20000)
    peticiones: int | None = Field(None, ge=0, le=100000)      # peticiones a la API en la última actualización completa
    bytes_red: int | None = Field(None, ge=0)
    origen: str = Field("app", max_length=20)                  # app | metrickit


def guardar_app(m: MetricasApp) -> None:
    with pool().connection() as con:
        con.execute("""INSERT INTO rendimiento_app (version, build, modelo, ios, arranque_ms, hoy_datos_ms, hoy_cache, bloqueos_s, memoria_mb,
                       peticiones, bytes_red, origen) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [m.version, m.build, m.modelo, m.ios, m.arranque_ms, m.hoy_datos_ms, m.hoy_cache, m.bloqueos_s, m.memoria_mb,
                     m.peticiones, m.bytes_red, m.origen])
        con.execute("DELETE FROM rendimiento_app WHERE recibido < now() - interval '180 days'")


def resumen_app(dias: int = 14) -> list[dict]:
    """Por build: medianas de arranque, de tiempo hasta datos en Hoy (con red y desde disco), bloqueos y peticiones."""
    with pool().connection() as con:
        filas = con.execute("""
            SELECT build, count(*) AS n, min(recibido) AS desde,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY arranque_ms) AS arranque,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY hoy_datos_ms) FILTER (WHERE hoy_cache IS NOT TRUE) AS hoy_red,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY hoy_datos_ms) FILTER (WHERE hoy_cache) AS hoy_disco,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY bloqueos_s) AS bloqueos,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY peticiones) AS peticiones,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY bytes_red) AS bytes
            FROM rendimiento_app WHERE recibido > now() - %s * interval '1 day'
            GROUP BY build ORDER BY max(recibido) DESC LIMIT 8""", [dias]).fetchall()
    r = lambda v: None if v is None else round(float(v))  # noqa: E731
    return [{"build": f["build"], "n": f["n"], "desde": f["desde"].isoformat(), "arranque_ms": r(f["arranque"]), "hoy_red_ms": r(f["hoy_red"]),
             "hoy_disco_ms": r(f["hoy_disco"]), "bloqueos_s": None if f["bloqueos"] is None else round(float(f["bloqueos"]), 1),
             "peticiones": r(f["peticiones"]), "bytes_red": r(f["bytes"])} for f in filas]


def frase(rs: list[dict], app: list[dict]) -> str:
    partes = []
    lentas = [r for r in rs if r["p95_ms"] > LENTA_MS and r["n"] >= 5]
    if lentas:
        l0 = lentas[0]
        partes.append(f"La ruta más lenta es {l0['ruta']} (la mitad de las veces tarda menos de {l0['p50_ms']} ms; "
                      f"en el peor 5 %, {l0['p95_ms']} ms).")
    elif rs:
        partes.append("Todas las rutas medidas responden con soltura.")
    else:
        partes.append("Aún no hay peticiones medidas desde el último arranque.")
    if app:
        a = app[0]
        if a.get("hoy_red_ms") is not None:
            partes.append(f"En la build {a['build']} Hoy muestra datos en {a['hoy_red_ms'] / 1000:.1f} s con red"
                          + (f" y en {a['hoy_disco_ms'] / 1000:.1f} s desde lo guardado" if a.get("hoy_disco_ms") is not None else "") + ".")
        if a.get("arranque_ms") is not None:
            partes.append(f"Arranque típico: {a['arranque_ms'] / 1000:.1f} s.")
    return " ".join(partes)


def informe(dias: int = 14) -> dict:
    rs = rutas()
    try:
        app = resumen_app(dias)
    except Exception:  # noqa: BLE001
        app = []
    return {"desde": datetime.fromtimestamp(_desde, timezone.utc).strftime("%Y-%m-%dT%H:%MZ"), "rutas": rs, "app": app,
            "lenta_ms": LENTA_MS, "frase": frase(rs, app)}


def breve() -> dict:
    """Para /api/estado-servicio: rutas lentas y la frase."""
    rs = rutas(5)
    return {"lentas": [r for r in rs if r["p95_ms"] > LENTA_MS and r["n"] >= 5], "frase": frase(rs, [])}


@router.get("/api/rendimiento")
async def rendimiento(dias: int = Query(14, ge=1, le=90), ruta: str | None = Query(None, max_length=120)):
    """Rendimiento: rutas más lentas desde el arranque (mediana, p95, máximo), histórico por día y métricas de la app por build."""
    out = await asyncio.to_thread(informe, dias)
    try:
        out["historico"] = await asyncio.to_thread(historico, ruta, dias)
    except Exception:  # noqa: BLE001
        out["historico"] = []
    return out


@router.post("/api/rendimiento/app", status_code=202)
async def rendimiento_app(m: MetricasApp):
    """La app manda su resumen de rendimiento (sin datos de la persona)."""
    await asyncio.to_thread(guardar_app, m)
    return {"ok": True}

