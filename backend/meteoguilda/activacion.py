"""Modo activación SOTA/POTA: buscar una cumbre (SOTA) o un parque (POTA) cerca o por referencia, y juntar en un solo informe la ventana
de tiempo para la antena, la propagación HF y VHF, los pasos de satélite, los repetidores al alcance y la lista de material.

- Cumbres SOTA: la lista oficial (storage.sota.org.uk/summitslist.csv, ~25 MB) se carga en la tabla `cumbres` y se renueva cada 7 días,
  en segundo plano, la primera vez que alguien busca (mientras tanto se responde con lo que haya y `cargando: true`).
- Parques POTA: la API pública de pota.app por recuadro (caché de 24 h), y se guardan también en `cumbres`.
Todo por reglas, sin IA."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import re
import time
from datetime import date, datetime, timezone

import httpx

from . import db, radio

log = logging.getLogger("meteoguilda.activacion")
SOTA_CSV = "https://storage.sota.org.uk/summitslist.csv"
SOTA_API = "https://api2.sota.org.uk/api/summits/"
POTA_API = "https://api.pota.app"
RENOVAR_S = 7 * 86400
REF_SOTA = re.compile(r"^[A-Z0-9]{1,4}/[A-Z]{2}-\d{3}$")
REF_POTA = re.compile(r"^[A-Z0-9]{1,4}-\d{4,5}$")
_carga: asyncio.Task | None = None
_pota_cache: dict[tuple, tuple[float, list[dict]]] = {}


# ---------- datos de cumbres y parques ----------
def parse_sota(texto: str, hoy: date | None = None) -> list[tuple]:
    """Filas válidas hoy del CSV oficial: (ref, nombre, lat, lon, alt_m, puntos)."""
    hoy = hoy or date.today()
    lineas = texto.splitlines()
    if lineas and lineas[0].startswith("SOTA Summits List"):
        lineas = lineas[1:]
    out = []
    for f in csv.DictReader(lineas):
        try:
            hasta = datetime.strptime(f["ValidTo"], "%d/%m/%Y").date()
            desde = datetime.strptime(f["ValidFrom"], "%d/%m/%Y").date()
            if not desde <= hoy <= hasta:
                continue
            out.append((f["SummitCode"].strip().upper(), f["SummitName"].strip()[:120], float(f["Latitude"]), float(f["Longitude"]),
                        int(float(f["AltM"])), int(float(f["Points"] or 0))))
        except (KeyError, ValueError):
            continue
    return out


def guardar(filas: list[tuple], programa: str) -> int:
    """Inserta o actualiza (ref, nombre, lat, lon, alt_m, puntos)."""
    if not filas:
        return 0
    with db.pool().connection() as con, con.transaction():     # la conexión va en autocommit: la tabla temporal vive hasta el final del bloque
        with con.cursor() as cur:
            cur.execute("CREATE TEMP TABLE IF NOT EXISTS cumbres_tmp (ref TEXT, nombre TEXT, lat REAL, lon REAL, alt_m INT, puntos INT) ON COMMIT DROP")
            with cur.copy("COPY cumbres_tmp (ref, nombre, lat, lon, alt_m, puntos) FROM STDIN") as cp:
                for f in filas:
                    cp.write_row(f)
            cur.execute("INSERT INTO cumbres (ref, programa, nombre, lat, lon, alt_m, puntos, geom, actualizado) "
                        "SELECT DISTINCT ON (ref) ref, %s, nombre, lat, lon, alt_m, puntos, ST_SetSRID(ST_MakePoint(lon, lat), 4326)::geography, now() FROM cumbres_tmp "
                        "ON CONFLICT (ref) DO UPDATE SET nombre = EXCLUDED.nombre, lat = EXCLUDED.lat, lon = EXCLUDED.lon, alt_m = EXCLUDED.alt_m, "
                        "puntos = EXCLUDED.puntos, geom = EXCLUDED.geom, actualizado = now()", [programa])
            return cur.rowcount


def _sota_al_dia() -> bool:
    with db.pool().connection() as con:
        f = con.execute("SELECT max(actualizado) AS t, count(*) AS n FROM cumbres WHERE programa = 'sota'").fetchone()
    return bool(f["n"]) and f["t"] is not None and (datetime.now(timezone.utc) - f["t"]).total_seconds() < RENOVAR_S


async def cargar_sota(http: httpx.AsyncClient) -> int:
    r = await http.get(SOTA_CSV, timeout=120)
    r.raise_for_status()
    filas = await asyncio.to_thread(parse_sota, r.text)
    n = await asyncio.to_thread(guardar, filas, "sota")
    with db.pool().connection() as con:   # las que ya no son válidas
        con.execute("DELETE FROM cumbres WHERE programa = 'sota' AND actualizado < now() - interval '1 hour'")
    log.info("SOTA: %s cumbres válidas", n)
    return n


def asegurar_sota(http: httpx.AsyncClient) -> bool:
    """Lanza la carga en segundo plano si hace falta. True si se está cargando."""
    global _carga
    if _carga and not _carga.done():
        return True
    try:
        if _sota_al_dia():
            return False
    except Exception:  # noqa: BLE001
        return False

    async def correr():
        try:
            await cargar_sota(http)
        except Exception as e:  # noqa: BLE001
            log.warning("SOTA: no se pudo cargar la lista: %s", e)
    _carga = asyncio.get_running_loop().create_task(correr())
    return True


async def pota_cerca(http: httpx.AsyncClient, lat: float, lon: float, km: float) -> list[dict]:
    d_lat = km / 111.0
    d_lon = km / (111.0 * max(0.2, math.cos(math.radians(lat))))
    k = (round(lat, 1), round(lon, 1), round(km))
    hit = _pota_cache.get(k)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    r = await http.get(f"{POTA_API}/park/grids/{lat - d_lat:.4f}/{lon - d_lon:.4f}/{lat + d_lat:.4f}/{lon + d_lon:.4f}/0", timeout=20)
    r.raise_for_status()
    out = []
    for f in (r.json().get("features") or []):
        p, g = f.get("properties") or {}, (f.get("geometry") or {}).get("coordinates") or []
        if p.get("reference") and len(g) == 2:
            out.append({"ref": p["reference"].upper(), "nombre": p.get("name") or p["reference"], "lat": float(g[1]), "lon": float(g[0])})
    if len(_pota_cache) > 300:
        _pota_cache.clear()
    _pota_cache[k] = (time.time(), out)
    try:
        await asyncio.to_thread(guardar, [(p["ref"], p["nombre"][:120], p["lat"], p["lon"], None, None) for p in out], "pota")
    except Exception as e:  # noqa: BLE001
        log.warning("POTA: no se guardaron: %s", e)
    return out


def _dist_km(a: tuple, b: tuple) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def sota_cerca(lat: float, lon: float, km: float, n: int = 25) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute(
            "SELECT ref, programa, nombre, lat, lon, alt_m, puntos, ST_Distance(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) AS d FROM cumbres "
            "WHERE programa = 'sota' AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s) ORDER BY d LIMIT %s",
            [lon, lat, lon, lat, km * 1000, n]).fetchall()
    return [_fila(f, f["d"] / 1000) for f in filas]


def _fila(f: dict, dist: float | None) -> dict:
    return {"ref": f["ref"], "programa": f["programa"], "nombre": f["nombre"], "lat": round(f["lat"], 5), "lon": round(f["lon"], 5), "alt_m": f.get("alt_m"),
            "puntos": f.get("puntos"), "dist_km": round(dist, 1) if dist is not None else None, "locator": radio.to_locator(f["lat"], f["lon"])}


async def cerca(http: httpx.AsyncClient, lat: float, lon: float, km: float = 25, programa: str = "todos") -> dict:
    cargando = False
    sota: list[dict] = []
    pota: list[dict] = []
    if programa in ("sota", "todos"):
        cargando = asegurar_sota(http)
        sota = await asyncio.to_thread(sota_cerca, lat, lon, km)
    if programa in ("pota", "todos"):
        try:
            pota = [{**_fila({**p, "programa": "pota"}, _dist_km((lat, lon), (p["lat"], p["lon"])))} for p in await pota_cerca(http, lat, lon, km)]
            pota = sorted([p for p in pota if p["dist_km"] <= km], key=lambda p: p["dist_km"])[:25]
        except (httpx.HTTPError, ValueError) as e:
            log.warning("POTA: %s", e)
    return {"lugares": sorted(sota + pota, key=lambda p: p["dist_km"]), "cargando_sota": cargando,
            "nota": "SOTA: lista oficial de cumbres válidas hoy. POTA: parques de pota.app (la posición es la de referencia del parque, no un punto de acceso)."}


async def por_ref(http: httpx.AsyncClient, ref: str) -> dict | None:
    ref = ref.strip().upper()
    with db.pool().connection() as con:
        f = con.execute("SELECT * FROM cumbres WHERE ref = %s", [ref]).fetchone()
    if f:
        return _fila(f, None)
    try:
        if REF_SOTA.match(ref):
            r = await http.get(SOTA_API + ref, timeout=15)
            if r.status_code == 200 and r.content and (j := r.json()) and j.get("latitude") is not None:
                return _fila({"ref": ref, "programa": "sota", "nombre": j.get("name") or ref, "lat": float(j["latitude"]), "lon": float(j["longitude"]),
                              "alt_m": j.get("altM"), "puntos": j.get("points")}, None)
        elif REF_POTA.match(ref):
            r = await http.get(f"{POTA_API}/park/{ref}", timeout=15)
            if r.status_code == 200 and r.content and (j := r.json()) and j.get("latitude") is not None:
                return _fila({"ref": ref, "programa": "pota", "nombre": j.get("name") or ref, "lat": float(j["latitude"]), "lon": float(j["longitude"])}, None)
    except (httpx.HTTPError, ValueError) as e:
        log.warning("referencia %s: %s", ref, e)
    return None


def por_nombre(q: str, n: int = 8) -> list[dict]:
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM cumbres WHERE nombre ILIKE %s ORDER BY programa, puntos DESC NULLS LAST LIMIT %s", [f"%{q.strip()}%", n]).fetchall()
    return [_fila(f, None) for f in filas]


# ---------- el informe ----------
LAPSE = 0.0065   # °C por metro


def temp_cumbre(temp_modelo: float | None, alt_modelo: float | None, alt_cumbre: float | None) -> float | None:
    """La temperatura del modelo corregida a la altitud de la cumbre (−6,5 °C por km)."""
    if temp_modelo is None:
        return None
    if alt_modelo is None or alt_cumbre is None:
        return temp_modelo
    return round(temp_modelo - (alt_cumbre - alt_modelo) * LAPSE, 1)


def material(lugar: dict, horas: list[dict], alt_modelo: float | None) -> list[str]:
    """Lista de material según el tiempo de la ventana y el programa."""
    sota = lugar.get("programa") == "sota"
    out = ["Equipo QRP o FM portátil y baterías cargadas (y una de reserva)", "Antena y cable coaxial; adaptador o acoplador",
           "Cuaderno o app de log; reloj en UTC", "Teléfono cargado y batería externa"]
    temps = [t for t in (temp_cumbre(h.get("temp_c"), alt_modelo, lugar.get("alt_m")) for h in horas) if t is not None]
    rachas = [h.get("racha_kmh") or 0 for h in horas]
    lluvia = sum(h.get("lluvia_mm") or 0 for h in horas)
    if sota:
        out += ["Mástil ligero y tirantes (o antena que no necesite mástil)", "Agua, algo de comida y frontal"]
    else:
        out += ["Mástil o soporte (respeta las normas del parque: sin clavar en el suelo si no se permite)"]
    if temps and min(temps) <= 5:
        out.append(f"Abrigo, gorro y guantes: hasta {min(temps):g} °C{' en la cumbre' if sota else ''}")
    if temps and min(temps) <= 0:
        out.append("Calentadores de manos y algo para aislarte del suelo")
    if rachas and max(rachas) >= 40:
        out.append(f"Tirantes extra y piquetas: rachas de hasta {max(rachas):g} km/h")
    if lluvia >= 0.5:
        out.append("Impermeable y bolsa estanca para la radio")
    if temps and max(temps) >= 25:
        out.append("Más agua, gorra y crema solar")
    if any("tormenta" in m for h in horas for m in h.get("motivos") or []):
        out.append("Hay riesgo de tormenta: ten un plan para bajar y desconectar la antena")
    return out


def construir(lugar: dict, ventanas: dict, repetidores: list[dict], ahora: datetime) -> dict:
    """Informe de activación a partir de /api/radio/ventanas (modo portátil) y los repetidores cercanos. Puro: sin red."""
    tramos = ventanas.get("tramos") or []
    horas = ventanas.get("horas_campo") or []
    alt_modelo = (ventanas.get("ubicacion") or {}).get("altitud_m")
    # mejor tramo de las próximas 48 h según la nota global (ya penaliza el mal tiempo en modo portátil)
    mejor = max(tramos, key=lambda t: t.get("total") or 0) if tramos else None
    hoy = [t for t in tramos if datetime.fromisoformat(t["desde"]).date() == ahora.date()]
    if not mejor or (mejor.get("total") or 0) < 40:
        veredicto = "Ningún tramo de las próximas 48 h es bueno para activar: mal tiempo o malas condiciones."
    else:
        cp = mejor.get("campo") or {}
        t = datetime.fromisoformat(mejor["desde"]).astimezone(timezone.utc)
        veredicto = (f"Mejor tramo: {t:%d/%m} a las {t:%H:%M} UTC (nota {mejor['total']}/100, mejor para {mejor.get('mejor', 'hf').upper()})"
                     + (f"; ojo: {', '.join(cp.get('motivos') or [])}" if cp.get("nivel") else "; tiempo sin problemas para la antena") + ".")
    sota = lugar.get("programa") == "sota"
    return {
        "lugar": lugar, "veredicto": veredicto,
        "mejor_tramo": mejor, "tramos": tramos, "hoy": hoy, "solar": ventanas.get("solar"),
        "temp_cumbre_c": [temp_cumbre(h.get("temp_c"), alt_modelo, lugar.get("alt_m")) for h in horas[:24]] if sota else None,
        "repetidores": [{**{k: r.get(k) for k in ("callsign", "name", "band", "freq_mhz", "shift_khz", "tone_hz", "mode", "network", "city")},
                         "dist_km": round(r["dist_km"], 1) if r.get("dist_km") is not None else None, "cubre": r.get("covers_point")} for r in repetidores[:8]],
        "vhf": ["2 m FM: llamada en 145,500 MHz", "70 cm FM: llamada en 433,500 MHz", "Avisa en SOTAwatch / POTA spots antes de empezar"],
        "material": material(lugar, horas[:12], alt_modelo),
        "reglas": ("SOTA: activación válida con 4 contactos desde la zona de activación (≤ 25 m de desnivel bajo la cima), sin vehículo y con alimentación portátil."
                   if sota else "POTA: activación válida con 10 contactos desde dentro del parque el mismo día UTC."),
        "aviso": ventanas.get("aviso"),
    }
