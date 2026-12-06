"""Radio práctica (dic-2026): memorias para la emisora, radio por el camino y favoritos.

- Memorias: los repetidores de una zona (o de una ruta, en el orden en que se encuentran) listos para cargar en la emisora:
  CSV de CHIRP (solo analógicos FM: es lo que programa CHIRP) o CSV general (todos los modos, con color code, red y coordenadas).
- Radio por el camino: a lo largo de una ruta, cada ~5 km, qué repetidores llegan (según su cobertura estimada), cuántas emisoras FM
  se oyen, el % del recorrido con repetidor, los huecos y los repetidores que más camino cubren.
- Favoritos: repetidores y centros emisores guardados en la cuenta (con el estado en BrandMeister de los DMR).
Nunca inventa coberturas: lo que no está calculado se dice (`sin_calcular`) y se pone a la cola."""
from __future__ import annotations

import asyncio
import csv
import io
import math
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import db, radio, radio_dmr, radiodifusion, routing
from .account import current

router = APIRouter()
MAX_FAVORITOS = 100
MAX_MUESTRAS = 120
CHIRP_COLS = ["Location", "Name", "Frequency", "Duplex", "Offset", "Tone", "rToneFreq", "cToneFreq", "DtcsCode", "DtcsPolarity",
              "RxDtcsCode", "CrossMode", "Mode", "TStep", "Skip", "Power", "Comment", "URCALL", "RPT1CALL", "RPT2CALL", "DVCODE"]
CSV_COLS = ["Nombre", "Indicativo", "RX MHz", "TX MHz", "Desplazamiento kHz", "Modo", "Subtono Hz", "Color code", "Red", "Banda",
            "Ciudad", "Lat", "Lon", "Distancia km"]


# ---------- memorias ----------
def _modo(m: str | None) -> str | None:
    return radio_dmr._modo(m)


def _nombre(r: dict, n: int = 8) -> str:
    return (r.get("callsign") or r.get("name") or "REP")[:n].upper()


def chirp_csv(filas: list[dict]) -> str:
    """CSV de CHIRP con los repetidores analógicos (FM). Desplazamiento como Duplex +/− y Offset en MHz; subtono CTCSS como «Tone»."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CHIRP_COLS)
    n = 0
    for r in filas:
        if (r.get("mode") or "FM").upper() != "FM" or not r.get("freq_mhz"):
            continue
        sh = r.get("shift_khz") or 0
        tono = r.get("tone_hz")
        w.writerow([n, _nombre(r), f"{r['freq_mhz']:.6f}", "+" if sh > 0 else "-" if sh < 0 else "", f"{abs(sh) / 1000:.6f}",
                    "Tone" if tono else "", f"{tono or 88.5:.1f}", f"{tono or 88.5:.1f}", "023", "NN", "023", "Tone->Tone", "FM",
                    "12.50" if (r.get("freq_mhz") or 0) > 300 else "5.00", "", "5.0W",
                    " ".join(x for x in (r.get("city"), r.get("name")) if x)[:60], "", "", "", ""])
        n += 1
    return out.getvalue()


def general_csv(filas: list[dict]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CSV_COLS)
    for r in filas:
        f, sh = r.get("freq_mhz") or 0, r.get("shift_khz") or 0
        w.writerow([_nombre(r, 16), r.get("callsign") or "", f"{f:.5f}", f"{f + sh / 1000:.5f}", sh, r.get("mode") or "",
                    r.get("tone_hz") or "", r.get("color_code") if r.get("color_code") is not None else "", r.get("network") or "",
                    r.get("band") or "", r.get("city") or "", round(r["lat"], 5), round(r["lon"], 5),
                    round(r["dist_km"], 1) if r.get("dist_km") is not None else ""])
    return out.getvalue()


def ficha(r: dict) -> dict:
    sh = r.get("shift_khz") or 0
    return {"id": r["id"], "indicativo": r.get("callsign"), "nombre": r.get("name"), "modo": r.get("mode"), "banda": r.get("band"),
            "rx_mhz": r.get("freq_mhz"), "tx_mhz": round((r.get("freq_mhz") or 0) + sh / 1000, 5), "shift_khz": sh, "tono_hz": r.get("tone_hz"),
            "color_code": r.get("color_code"), "red": r.get("network"), "ciudad": r.get("city"), "lat": r["lat"], "lon": r["lon"],
            "dist_km": round(r["dist_km"], 1) if r.get("dist_km") is not None else None, "km_ruta": r.get("km_ruta")}


def _por_ruta(coords: list[tuple[float, float]], modo: str | None, banda: str | None) -> list[dict]:
    """Repetidores que cubren algún tramo de la ruta, ordenados por el km donde aparecen por primera vez."""
    filas = radio.repeaters_along(coords)
    m, cum = _modo(modo), routing.cumulative_km(coords)
    out = []
    for r in filas:
        if (m and r.get("mode") != m) or (banda and r.get("band") != banda):
            continue
        i = min(range(len(coords)), key=lambda k: (coords[k][0] - r["lat"]) ** 2 + ((coords[k][1] - r["lon"]) * math.cos(math.radians(r["lat"]))) ** 2)
        out.append({**r, "km_ruta": round(cum[i], 1)})
    return sorted(out, key=lambda r: r["km_ruta"])


def _salida(filas: list[dict], formato: str, nombre: str):
    if formato == "json":
        return {"repetidores": [ficha(r) for r in filas], "total": len(filas),
                "nota": "Datos de BrandMeister y HearHam: comprueba frecuencia y subtono antes de transmitir."}
    if formato == "chirp":
        txt = chirp_csv(filas)
    else:
        txt = general_csv(filas)
    return Response(content=txt, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}-{formato}.csv"'})


@router.get("/api/radio/memorias")
async def memorias(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), km: float = Query(30, ge=1, le=150),
                   modo: str | None = Query("FM", max_length=10), banda: str | None = Query(None, max_length=6),
                   formato: Literal["chirp", "csv", "json"] = "json", limite: int = Query(100, ge=1, le=500)):
    """Memorias para la emisora con los repetidores a menos de `km`: CSV de CHIRP (FM analógico), CSV general (todos los modos) o JSON."""
    from .main import limit
    limit(request, "point")
    try:
        filas = await asyncio.to_thread(radio.repeaters_near, lat, lon, km, _modo(modo), banda, limite)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "Base de datos no disponible") from e
    return _salida(filas, formato, "repetidores")


class RutaRadioIn(BaseModel):
    coords: list[list[float]] | None = Field(None, max_length=5000)
    ruta_id: int | None = None
    modo: str | None = Field("FM", max_length=10)
    banda: str | None = Field(None, max_length=6)
    formato: Literal["chirp", "csv", "json"] = "json"
    paso_km: float = Field(5, ge=1, le=20)


def _coords(request: Request, req: RutaRadioIn) -> list[tuple[float, float]]:
    if req.ruta_id is not None:
        from . import rutas_guardadas
        r = rutas_guardadas.una(current(request)["sub"], req.ruta_id)
        if not r:
            raise HTTPException(404, "No existe esa ruta guardada")
        pts = r.get("traza") or [[w["lat"], w["lon"]] for w in r["waypoints"]]
    else:
        pts = req.coords or []
    c = [(float(p[0]), float(p[1])) for p in pts if len(p) >= 2 and -90 <= p[0] <= 90 and -180 <= p[1] <= 180]
    if len(c) < 2:
        raise HTTPException(422, "Indica al menos dos puntos o una ruta guardada")
    return routing.thin(c, 600)


@router.post("/api/radio/memorias/ruta")
async def memorias_ruta(request: Request, req: RutaRadioIn):
    """Memorias con los repetidores que cubren alguna parte de la ruta (coords [[lat, lon], …] o ruta_id), en el orden del camino."""
    from .main import limit
    limit(request, "point")
    c = _coords(request, req)
    try:
        filas = await asyncio.to_thread(_por_ruta, c, req.modo, req.banda)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "Base de datos no disponible") from e
    return _salida(filas, req.formato, "ruta")


# ---------- radio por el camino ----------
def muestras(coords: list[tuple[float, float]], paso_km: float) -> list[tuple[float, float, float]]:
    """(km, lat, lon) cada `paso_km` a lo largo de la ruta (incluye el principio y el final), como mucho MAX_MUESTRAS."""
    cum = routing.cumulative_km(coords)
    total = cum[-1]
    paso = max(paso_km, total / (MAX_MUESTRAS - 1)) if total > 0 else paso_km
    out, k, objetivo = [], 0, 0.0
    while objetivo <= total + 1e-9:
        while k < len(cum) - 2 and cum[k + 1] < objetivo:
            k += 1
        seg = cum[k + 1] - cum[k] if k + 1 < len(cum) else 0
        t = 0 if seg <= 0 else min(1.0, max(0.0, (objetivo - cum[k]) / seg))
        a, b = coords[k], coords[min(k + 1, len(coords) - 1)]
        out.append((round(objetivo, 2), a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
        objetivo += paso
    if out and out[-1][0] < total - 0.01:
        out.append((round(total, 2), coords[-1][0], coords[-1][1]))
    return out


def resumir_tramos(tramos: list[dict], paso: float) -> dict:
    """% de recorrido con algún repetidor, huecos sin ninguno y los repetidores que más camino cubren."""
    con = [t for t in tramos if t["n_repetidores"]]
    huecos, ini = [], None
    for t in tramos:
        if not t["n_repetidores"] and ini is None:
            ini = t["km"]
        elif t["n_repetidores"] and ini is not None:
            huecos.append({"desde_km": ini, "hasta_km": t["km"]})
            ini = None
    if ini is not None:
        huecos.append({"desde_km": ini, "hasta_km": tramos[-1]["km"]})
    cuenta: dict[int, dict] = {}
    for t in tramos:
        for r in t["repetidores"]:
            c = cuenta.setdefault(r["id"], {**r, "tramos": 0})
            c["tramos"] += 1
    mejores = sorted(cuenta.values(), key=lambda r: -r["tramos"])[:8]
    for m in mejores:
        m["km_cubiertos"] = round(m.pop("tramos") * paso, 1)
    return {"cobertura_pct": round(100 * len(con) / len(tramos)) if tramos else 0, "huecos": huecos, "mejores": mejores}


def radio_por_ruta(coords: list[tuple[float, float]], modo: str | None, banda: str | None, paso_km: float = 5) -> dict:
    ms = muestras(coords, paso_km)
    m = _modo(modo)
    tramos, sin = [], set()
    for km, la, lo in ms:
        filas = radio.repeaters_near(la, lo, 80, m, banda, 200)
        llegan = [r for r in filas if r.get("covers_point")]
        sin |= {r["id"] for r in filas if not r.get("has_coverage")}
        fm = radiodifusion.punto(la, lo)["frecuencias"]
        tramos.append({"km": km, "lat": round(la, 5), "lon": round(lo, 5), "n_repetidores": len(llegan),
                       "repetidores": [{"id": r["id"], "indicativo": r.get("callsign"), "rx_mhz": r.get("freq_mhz"), "modo": r.get("mode")}
                                       for r in llegan[:4]], "fm": len(fm)})
    radio_dmr.encolar(sorted(sin)[:40])
    paso = (ms[-1][0] / max(len(ms) - 1, 1)) if ms else paso_km
    return {"distancia_km": ms[-1][0] if ms else 0, "paso_km": round(paso, 2), "tramos": tramos, **resumir_tramos(tramos, paso),
            "sin_calcular": len(sin),
            "nota": "Cobertura estimada por línea de vista con receptor a 1,5 m (portátil en mano); en coche con antena exterior se llega más lejos. "
                    + (f"{len(sin)} repetidores cercanos aún sin cobertura calculada (se calculan en segundo plano)." if sin else "")}


@router.post("/api/radio/ruta")
async def radio_ruta(request: Request, req: RutaRadioIn):
    """Radio por el camino: cada `paso_km` de la ruta (coords o ruta_id), qué repetidores llegan y cuántas emisoras FM se oyen;
    % del recorrido con repetidor, huecos sin cobertura y los repetidores que más camino cubren."""
    from .main import limit
    limit(request, "point")
    c = _coords(request, req)
    try:
        return await asyncio.to_thread(radio_por_ruta, c, req.modo, req.banda, req.paso_km)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(503, "Base de datos no disponible") from e


# ---------- favoritos ----------
class FavIn(BaseModel):
    tipo: Literal["repetidor", "emisora", "radio"]
    ref: str = Field(min_length=1, max_length=60)
    nombre: str | None = Field(None, max_length=80)


def de_persona(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute("SELECT id, tipo, ref, nombre, creado FROM radio_favoritos WHERE sub = %s ORDER BY id", [sub]).fetchall()
    return [{**f, "creado": f["creado"].isoformat()} for f in filas]


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM radio_favoritos WHERE sub = %s", [sub]).rowcount


def anadir(sub: str, f: FavIn) -> dict:
    with db.pool().connection() as con:
        n = con.execute("SELECT count(*) AS n FROM radio_favoritos WHERE sub = %s", [sub]).fetchone()["n"]
        if n >= MAX_FAVORITOS:
            raise HTTPException(409, "Has llegado al máximo de favoritos de radio")
        r = con.execute("INSERT INTO radio_favoritos (sub, tipo, ref, nombre) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (sub, tipo, ref) DO UPDATE SET nombre = COALESCE(EXCLUDED.nombre, radio_favoritos.nombre) RETURNING id",
                        [sub, f.tipo, f.ref.strip(), (f.nombre or "").strip() or None]).fetchone()
    return {"id": r["id"]}


async def detallar(http, favs: list[dict], lat: float | None = None, lon: float | None = None) -> list[dict]:
    """Añade a cada favorito su ficha (repetidor o centro emisor) y, en los DMR, si está conectado a BrandMeister. Las radios
    (tipo «radio») traen sus frecuencias más cercanas a lat/lon."""
    out = []
    for f in favs:
        d = {**f}
        if f["tipo"] == "radio":
            b = await asyncio.to_thread(radiodifusion.buscar, f["ref"], lat, lon, 150, 1)
            if b["radios"]:
                r = b["radios"][0]
                d["radio"] = {"nombre": r["radio"], "llega_aqui": r["llega_aqui"], "fm": r["fm"][:4], "dab": r["dab"][:2]}
            out.append(d)
            continue
        if f["tipo"] == "repetidor" and f["ref"].isdigit():
            r = await asyncio.to_thread(radio.get_repeater, int(f["ref"]), False)
            if r:
                d["repetidor"] = ficha(r)
                if r.get("dmr_id") and http is not None:
                    bm = await radio_dmr.estado_bm(http, int(r["dmr_id"]))
                    d["brandmeister"] = {"en_linea": bm["en_linea"], "hace_min": bm["hace_min"]} if bm else None
        elif f["tipo"] == "emisora":
            s = radiodifusion.sitio(f["ref"])
            if s:
                s.pop("cobertura", None)
                d["emisora"] = s
        out.append(d)
    return out


@router.get("/api/radio/favoritos")
async def favoritos(request: Request, lat: float | None = Query(None, ge=-90, le=90), lon: float | None = Query(None, ge=-180, le=180)):
    """Tus repetidores, centros emisores y radios favoritos con su ficha; en los DMR, si están conectados a BrandMeister ahora; en las
    radios, sus frecuencias más cercanas a lat/lon y si llegan ahí."""
    sub = current(request)["sub"]
    favs = await asyncio.to_thread(de_persona, sub)
    return {"favoritos": await detallar(request.app.state.http, favs, lat, lon), "maximo": MAX_FAVORITOS}


@router.post("/api/radio/favoritos")
async def favorito_nuevo(request: Request, f: FavIn):
    """Guarda un repetidor (ref = id) o un centro emisor (ref = id de /api/radiodifusion/mapa) en favoritos."""
    sub = current(request)["sub"]
    if f.tipo == "repetidor" and (not f.ref.isdigit() or not await asyncio.to_thread(radio.get_repeater, int(f.ref), False)):
        raise HTTPException(404, "Repetidor no encontrado")
    if f.tipo == "emisora" and not radiodifusion.sitio(f.ref):
        raise HTTPException(404, "Centro emisor no encontrado")
    if f.tipo == "radio":
        k = radiodifusion.coincidencias(f.ref)
        if not k:
            raise HTTPException(404, "No conozco ninguna radio con ese nombre")
        f = FavIn(tipo="radio", ref=radiodifusion._nombres()[k[0]][:60], nombre=f.nombre)
    return await asyncio.to_thread(anadir, sub, f)


@router.delete("/api/radio/favoritos/{fid}", status_code=204)
def favorito_borrar(request: Request, fid: int):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM radio_favoritos WHERE id = %s AND sub = %s", [fid, sub]).rowcount:
            raise HTTPException(404, "No existe ese favorito")
