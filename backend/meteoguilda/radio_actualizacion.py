"""Datos de radio FM y DAB+ al día (paquete N-radio, dic-2026).

- Francia (Arcom «Ma radio FM et DAB+»): una vez al mes se repasan las páginas de las ~1.260 radios (≈ 1 petición/s, ~20 min) y se
  comparan sus filas (emisor → tipo, frecuencia o bloque, radio, sitio) con la foto anterior (la primera, la de los datos publicados:
  data/arcom_filas.json.gz). De los emisores nuevos o con otra frecuencia se baja su ficha (coordenadas, p.a.r., diagrama) y se
  guarda un parche «alta»; de los que ya no están, uno «baja». Los parches se aplican sobre data/radiodifusion.json al arrancar y
  tras cada comprobación (las coberturas de los centros que cambian se recalculan solas por su firma).
- España (MTDFP): los listados de FM local, municipal, autonómica y estatal son PDF/XLS que se procesan fuera del servidor; aquí se
  vigila si cambian (fecha y tamaño de cada documento) para avisar de que hay que regenerarlos.

Si hay cambios se avisa por push a las cuentas de revisión (MG_ADMIN_SUBS). Si la Arcom responde a medias (menos del 80 % de las
filas de la foto anterior), no se aplica nada."""
from __future__ import annotations

import asyncio
import base64
import gzip
import html as htmlmod
import json
import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from importlib import resources

import httpx
from fastapi import APIRouter, Request

from . import radiodifusion as rd
from .db import pool

router = APIRouter()
log = logging.getLogger("meteoguilda.radio_actualizacion")
UA = "Mozilla/5.0 (compatible; MeteoGuilda-datos/1.0)"
ARCOM = "https://www.arcom.fr"
ARCOM_LISTA = "/radio-et-audio-numerique/radio-fm-dab/radios"
MTDFP = "https://digital.gob.es"
MTDFP_PAGINAS = {p: f"/telecomunicaciones-infraestructuras-digitales/areas-interes/espectro-radioelectrico/servicio-radiodifusion-sonora-tv/"
                    f"estaciones-radiodifusion-fm/{p}.html" for p in ("fm-local", "fm-municipal", "fm-autonomico", "fm-estatal")}
CADA_DIAS = 30
PAUSA_S = 0.8
MIN_FRACCION = 0.8
_estado = {"en_marcha": False, "aplicados": False, "parches": 0}


# ---------- lectura de páginas de la Arcom ----------
def _txt(x: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", x)).replace("\xa0", " ")).strip()


def radios_de_lista(h: str) -> list[str]:
    return sorted(set(re.findall(r'href="(/radio-et-audio-numerique/radio-fm-dab/radios/[a-z0-9-]+)"', h)))


def filas_de_radio(h: str) -> dict[str, list[str]]:
    """Página de una radio → {ruta del emisor: [tipo, frecuencia, radio (tipo), sitio, nombre de la página]}."""
    nombre = _txt((re.search(r"<h1[^>]*>(.*?)</h1>", h, flags=re.S) or [None, ""])[1])
    out = {}
    for tr in re.findall(r"<tr>(.*?)</tr>", h, flags=re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)
        enc = re.search(r'data-action-url="([A-Za-z0-9+/=]+)"', tr)
        if len(tds) < 4 or not enc:
            continue
        try:
            p = urllib.parse.unquote(base64.b64decode(enc[1]).decode())
        except Exception:  # noqa: BLE001
            continue
        if "/emetteur/" in p:
            out[p] = [_txt(tds[0]), _txt(tds[1]), _txt(tds[2]), _txt(tds[3]), nombre]
    return out


def _campos(h: str) -> dict[str, str]:
    return {_txt(t): _txt(v) for t, v in re.findall(r'<h3[^>]*>(.*?)</h3>\s*<p[^>]*>(.*?)</p>', h, flags=re.S)}


def _dms(s: str | None) -> float | None:
    m = re.match(r"(\d+)º\s*([NSEWO])\s*(\d+)'\s*(\d+)", s or "")
    if not m:
        return None
    v = int(m[1]) + int(m[3]) / 60 + int(m[4]) / 3600
    return -v if m[2] in "SWO" else v


def _num(s: str | None) -> float | None:
    m = re.search(r"-?\d+(?:[.,]\d+)?", s or "")
    return float(m[0].replace(",", ".")) if m else None


def _es_dab(fila: list[str], c: dict | None = None) -> bool:
    return "DAB" in ((c or {}).get("Type d'émetteur") or fila[0]).upper()


def _radio(fila: list[str], c: dict | None = None) -> str:
    return (c or {}).get("Service de radio") or re.sub(r"\s*\(.*\)$", "", fila[2]) or fila[4]


def _bloque(texto: str) -> str | None:
    m = re.search(r"\b(\d{1,2}[A-F])\b", texto)
    return m[1] if m else None


def ficha_emisor(ruta: str, fila: list[str], h: str) -> dict | None:
    """Ficha de un emisor → {radio, dab, mhz|bloque, mux, sitio, dep, lat, lon, ant_m, alt_m, erp_kw, diag[36]} (como el generador)."""
    c = _campos(h)
    lat, lon = _dms(c.get("Latitude")), _dms(c.get("Longitude"))
    if lat is None or lon is None:
        return None
    texto_par = c.get("PAR max (Puissance apparente rayonnée)") or ""
    par, unidad = _num(texto_par), texto_par.lower()
    if par is not None and "dbw" in unidad:
        par = round(10 ** (par / 10) / 1000, 4)
    elif par is not None and " w" in unidad and "kw" not in unidad:
        par = par / 1000
    diag: dict[int, float] = {}
    tabla = re.search(r"Azimut.*?</table>", h, flags=re.S)
    if tabla:
        for a, d in re.findall(r"<td[^>]*>\s*(\d+)\s*</td>\s*<td[^>]*>\s*([\d.,]+)\s*</td>", tabla[0]):
            diag[int(a)] = float(d.replace(",", "."))
    frec = c.get("Fréquence") or fila[1]
    dab = _es_dab(fila, c)
    return {"ruta": ruta, "dab": dab, "radio": _radio(fila, c), "mhz": None if dab else _num(frec),
            "bloque": _bloque(f"{frec} {c.get('Bloc / Canal') or c.get('Bloc') or ''} {fila[1]}") if dab else None,
            "mux": c.get("Multiplex") or c.get("Nom du multiplex") or c.get("Opérateur de multiplex"),
            "sitio": c.get("Nom de l'émetteur") or fila[3], "dep": c.get("Département"), "lat": round(lat, 5), "lon": round(lon, 5),
            "ant_m": _num(c.get("Hauteur d'antenne")), "alt_m": _num(c.get("Altitude au sommet des antennes")), "erp_kw": par,
            "diag": [diag.get(a) for a in range(0, 360, 10)] if len(diag) >= 30 else None}


def baja_de(ruta: str, fila: list[str]) -> dict:
    dab = _es_dab(fila)
    return {"ruta": ruta, "dab": dab, "radio": _radio(fila), "mhz": None if dab else _num(fila[1]),
            "bloque": _bloque(fila[1]) if dab else None, "sitio": fila[3]}


def comparar(antes: dict[str, list[str]], ahora: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """(rutas nuevas o con otra frecuencia/radio, rutas que ya no están o han cambiado)."""
    altas = [r for r, f in ahora.items() if r not in antes or antes[r][:3] != f[:3]]
    bajas = [r for r, f in antes.items() if r not in ahora or ahora[r][:3] != f[:3]]
    return sorted(altas), sorted(bajas)


# ---------- parches sobre los datos ----------
def bonito(sit: str | None) -> str:
    p = [x.strip() for x in (sit or "").split(" - ") if x.strip()]
    if len(p) >= 3 and p[1].upper() == p[2].upper():
        p = p[:2]
    return " - ".join(q.title() for q in p[1:]) or (sit or "").title()


def _rds_conocidos() -> dict[str, str]:
    out: dict[str, str] = {}
    for s in rd.datos()["sitios"]:
        for e in s.get("emisoras", []):
            if e.get("rds") and e.get("nombre"):
                out.setdefault(rd._clave(e["nombre"]), e["rds"])
    return out


def aplicar_alta(e: dict, rds: dict[str, str] | None = None) -> str:
    """Añade un emisor de la Arcom a su sitio (fr:lat,lon) o crea el sitio. Devuelve el id del sitio."""
    d = rd.datos()
    sid = f"fr:{e['lat']:.3f},{e['lon']:.3f}"
    s = rd._por_id().get(sid)
    if s is None:
        dep = e.get("dep") or ""
        s = {"pais": "FR", "lat": e["lat"], "lon": e["lon"], "ubic": "exacta", "nombre": bonito(e.get("sitio")),
             "prov": dep.zfill(2) if dep.isdigit() else (dep if dep not in ("—", "") else None), "emisoras": [], "id": sid}
        d["sitios"].append(s)
        rd._por_id()[sid] = s
    s.pop("fuente", None), s.pop("n_fm", None), s.pop("n_dab", None), s.pop("operador", None)   # era un sitio solo de la ANFR
    if e.get("ant_m"):
        s["ant_m"] = max(s.get("ant_m") or 0, e["ant_m"])
        if e.get("alt_m") and e["alt_m"] > e["ant_m"]:
            s["cota_m"] = round(e["alt_m"] - e["ant_m"])
    erp = e.get("erp_kw") or 0
    if erp:
        az = s.get("erp_az") or [0.0] * 36
        for i, att in enumerate(e.get("diag") or [0] * 36):
            az[i] = max(az[i], round(erp * 10 ** (-(att or 0) / 10), 3))
        s["erp_az"] = az
    if e["dab"] and e.get("bloque"):
        bl = next((b for b in s.setdefault("dab", []) if b["bloque"] == e["bloque"]), None)
        if not bl:
            bl = {"bloque": e["bloque"], "radios": [], "erp_kw": 0}
            s["dab"].append(bl)
            s["dab"].sort(key=lambda b: b["bloque"])
        if e["radio"] not in bl["radios"]:
            bl["radios"] = sorted(bl["radios"] + [e["radio"]])
        bl["erp_kw"] = max(bl.get("erp_kw") or 0, erp)
        if e.get("mux"):
            bl["mux"] = e["mux"]
    elif e.get("mhz") and not any(abs(x["mhz"] - e["mhz"]) < 0.01 for x in s["emisoras"]):
        x = {"mhz": e["mhz"], "red": "fr", "nombre": e["radio"], "erp_kw": erp or None}
        r = (rds if rds is not None else _rds_conocidos()).get(rd._clave(e["radio"]))
        if r:
            x["rds"] = r
        s["emisoras"] = sorted(s["emisoras"] + [x], key=lambda y: y["mhz"])
    return sid


def aplicar_baja(e: dict) -> int:
    """Quita la emisión (radio + frecuencia o bloque) del sitio de ese nombre. Devuelve cuántas quitó."""
    nombre, n = bonito(e.get("sitio")), 0
    clave = rd._clave(e.get("radio"))
    for s in rd.datos()["sitios"]:
        if s["pais"] != "FR" or s.get("nombre") != nombre:
            continue
        if e["dab"]:
            for b in s.get("dab", []):
                if b["bloque"] == e.get("bloque") and any(rd._clave(r) == clave for r in b["radios"]):
                    b["radios"] = [r for r in b["radios"] if rd._clave(r) != clave]
                    n += 1
            s["dab"] = [b for b in s.get("dab", []) if b["radios"]]
        elif e.get("mhz"):
            antes = len(s["emisoras"])
            s["emisoras"] = [x for x in s["emisoras"] if not (abs(x["mhz"] - e["mhz"]) < 0.01 and rd._clave(x.get("nombre")) == clave)]
            n += antes - len(s["emisoras"])
    return n


def _refrescar() -> None:
    rd._indice.cache_clear()
    rd._nombres.cache_clear()


def aplicar_parches(forzar: bool = False) -> int:
    """Aplica los parches guardados sobre los datos (al arrancar; en la vuelta horaria solo si aún no se pudo)."""
    if _estado["aplicados"] and not forzar:
        return 0
    try:
        with pool().connection() as con:
            filas = con.execute("SELECT accion, emisor FROM radiodifusion_parches ORDER BY id").fetchall()
    except Exception as e:  # noqa: BLE001
        log.info("parches de radio: %s", e)
        return 0
    rds = _rds_conocidos()
    for f in filas:
        if f["accion"] == "alta":
            aplicar_alta(f["emisor"], rds)
        else:
            aplicar_baja(f["emisor"])
    _estado["aplicados"], _estado["parches"] = True, len(filas)
    if filas:
        _refrescar()
    return len(filas)


# ---------- comprobación ----------
async def _get(http: httpx.AsyncClient, url: str, intentos: int = 3) -> str:
    for i in range(intentos):
        try:
            r = await http.get(url, headers={"User-Agent": UA}, timeout=40, follow_redirects=True)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return ""
        except httpx.HTTPError as e:
            log.info("%s: %s", url, type(e).__name__)
        await asyncio.sleep(5 * (i + 1))
    return ""


def _foto(fuente: str) -> dict | None:
    with pool().connection() as con:
        f = con.execute("SELECT firma FROM radiodifusion_fuentes WHERE fuente = %s", [fuente]).fetchone()
    if f:
        return f["firma"]
    if fuente == "arcom":
        with gzip.open(resources.files("meteoguilda").joinpath("data/arcom_filas.json.gz").open("rb"), "rt", encoding="utf-8") as fh:
            return json.load(fh)
    return None


def _guardar(fuente: str, firma: dict, resumen: dict, cambio: bool) -> None:
    with pool().connection() as con:
        con.execute("INSERT INTO radiodifusion_fuentes (fuente, firma, comprobado, cambiado, resumen) VALUES (%s, %s, now(), "
                    "CASE WHEN %s THEN now() END, %s) ON CONFLICT (fuente) DO UPDATE SET firma = EXCLUDED.firma, comprobado = now(), "
                    "cambiado = CASE WHEN %s THEN now() ELSE radiodifusion_fuentes.cambiado END, resumen = EXCLUDED.resumen",
                    [fuente, json.dumps(firma, ensure_ascii=False), cambio, json.dumps(resumen, ensure_ascii=False), cambio])


async def comprobar_arcom(http: httpx.AsyncClient, pausa: float = PAUSA_S) -> dict:
    antes = await asyncio.to_thread(_foto, "arcom") or {}
    lista = await _get(http, ARCOM + ARCOM_LISTA)
    radios = radios_de_lista(lista)
    ahora: dict[str, list[str]] = {}
    for r in radios:
        ahora |= filas_de_radio(await _get(http, ARCOM + r))
        await asyncio.sleep(pausa)
    if not radios or len(ahora) < MIN_FRACCION * len(antes):
        res = {"ok": False, "radios": len(radios), "filas": len(ahora), "antes": len(antes),
               "nota": "La Arcom ha respondido a medias: no se aplica nada; se reintenta en la próxima vuelta."}
        with pool().connection() as con:
            con.execute("UPDATE radiodifusion_fuentes SET resumen = %s WHERE fuente = 'arcom'", [json.dumps(res)])
        return res
    altas, bajas = comparar(antes, ahora)
    nuevos = []
    for ruta in altas:
        e = ficha_emisor(ruta, ahora[ruta], await _get(http, ARCOM + ruta))
        if e:
            nuevos.append(e)
        await asyncio.sleep(pausa)
    quitados = [baja_de(r, antes[r]) for r in bajas]

    def guardar():
        with pool().connection() as con:
            for e in quitados:
                con.execute("INSERT INTO radiodifusion_parches (ruta, accion, emisor) VALUES (%s, 'baja', %s)", [e["ruta"], json.dumps(e)])
            for e in nuevos:
                con.execute("INSERT INTO radiodifusion_parches (ruta, accion, emisor) VALUES (%s, 'alta', %s)", [e["ruta"], json.dumps(e)])
        for e in quitados:
            aplicar_baja(e)
        rds = _rds_conocidos()
        for e in nuevos:
            aplicar_alta(e, rds)
        if quitados or nuevos:
            _refrescar()
            from . import radio_cambios
            radio_cambios.avisar([radio_cambios.de_parche("baja", e) for e in quitados] + [radio_cambios.de_parche("alta", e) for e in nuevos])
        res = {"ok": True, "radios": len(radios), "filas": len(ahora), "altas": len(nuevos), "bajas": len(quitados),
               "ejemplos": [f"+ {e['radio']} {e.get('mhz') or e.get('bloque')} ({bonito(e.get('sitio'))})" for e in nuevos[:5]]
               + [f"− {e['radio']} {e.get('mhz') or e.get('bloque')} ({bonito(e.get('sitio'))})" for e in quitados[:5]]}
        _guardar("arcom", ahora, res, bool(nuevos or quitados))
        return res
    return await asyncio.to_thread(guardar)


async def comprobar_mtdfp(http: httpx.AsyncClient, pausa: float = 0.5) -> dict:
    antes = await asyncio.to_thread(_foto, "mtdfp")
    ahora: dict[str, str] = {}
    for pagina, ruta in MTDFP_PAGINAS.items():
        h = await _get(http, MTDFP + ruta)
        for doc in sorted(set(re.findall(r'href="([^"]+\.(?:pdf|xlsx?))"', h))):
            url = doc if doc.startswith("http") else MTDFP + doc
            try:
                r = await http.head(url, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
                ahora[f"{pagina}|{doc.rsplit('/', 1)[-1]}"] = f"{r.headers.get('last-modified', '')}|{r.headers.get('content-length', '')}"
            except httpx.HTTPError:
                pass
            await asyncio.sleep(pausa)
    if not ahora:
        return {"ok": False, "nota": "No se han podido leer las páginas del MTDFP."}
    if antes is None:
        res = {"ok": True, "documentos": len(ahora), "cambiados": [], "nota": "Primera comprobación: se guarda como referencia."}
        await asyncio.to_thread(_guardar, "mtdfp", ahora, res, False)
        return res
    cambiados = sorted(k for k in set(antes) | set(ahora) if antes.get(k) != ahora.get(k))
    res = {"ok": True, "documentos": len(ahora), "cambiados": cambiados[:40], "n_cambiados": len(cambiados),
           "nota": ("Han cambiado listados del MTDFP: hay que regenerar los datos de España (proceso fuera del servidor)."
                    if cambiados else "Sin cambios en los listados del MTDFP.")}
    await asyncio.to_thread(_guardar, "mtdfp", ahora, res, bool(cambiados))
    return res


async def comprobar(http: httpx.AsyncClient) -> dict:
    if _estado["en_marcha"]:
        return {"en_marcha": True}
    _estado["en_marcha"] = True
    try:
        fr = await comprobar_arcom(http)
        es = await comprobar_mtdfp(http)
    finally:
        _estado["en_marcha"] = False
    partes = []
    if fr.get("altas") or fr.get("bajas"):
        partes.append(f"Francia: {fr.get('altas', 0)} emisores nuevos o cambiados y {fr.get('bajas', 0)} bajas, ya aplicados.")
    if es.get("n_cambiados"):
        partes.append(f"España: {es['n_cambiados']} listados del MTDFP han cambiado; hay que regenerar los datos.")
    if partes:
        from .radio_nombres import _push
        from .repetidor_propuestas import revisores
        await asyncio.to_thread(_push, sorted(revisores()), "Datos de radio actualizados", " ".join(partes), "/#/radio/fm",
                                f"datos-radio:{datetime.now(timezone.utc):%Y-%m-%d}")
    log.info("datos de radio: Arcom %s; MTDFP %s", fr, es)
    return {"arcom": fr, "mtdfp": es}


def _toca() -> bool:
    try:
        with pool().connection() as con:
            f = con.execute("SELECT comprobado FROM radiodifusion_fuentes WHERE fuente = 'arcom'").fetchone()
    except Exception:  # noqa: BLE001
        return False
    return not f or f["comprobado"] < datetime.now(timezone.utc) - timedelta(days=CADA_DIAS)


async def bucle(http: httpx.AsyncClient, espera_inicial_s: float = 900):
    """Cada 6 h mira si toca (más de 30 días desde la última comprobación de la Arcom) y comprueba las fuentes."""
    await asyncio.sleep(espera_inicial_s)
    while True:
        try:
            await asyncio.to_thread(aplicar_parches)
            if await asyncio.to_thread(_toca):
                await comprobar(http)
        except Exception as e:  # noqa: BLE001
            log.warning("actualización de datos de radio: %s", e)
        await asyncio.sleep(6 * 3600)


def estado() -> dict:
    d = rd.datos()
    try:
        with pool().connection() as con:
            fuentes = con.execute("SELECT fuente, comprobado, cambiado, resumen FROM radiodifusion_fuentes ORDER BY fuente").fetchall()
            n = con.execute("SELECT accion, count(*) AS n, max(detectado) AS ultimo FROM radiodifusion_parches GROUP BY accion").fetchall()
    except Exception:  # noqa: BLE001
        fuentes, n = [], []
    arc = next((f for f in fuentes if f["fuente"] == "arcom"), None)
    proxima = (arc["comprobado"] + timedelta(days=CADA_DIAS)) if arc else None
    return {"version_datos": d.get("version"), "fuentes_datos": d.get("fuentes"),
            "comprobaciones": [{"fuente": {"arcom": "Arcom (Francia)", "mtdfp": "MTDFP (España)"}.get(f["fuente"], f["fuente"]),
                                "comprobado": f["comprobado"].isoformat(), "cambiado": f["cambiado"].isoformat() if f["cambiado"] else None,
                                "resumen": f["resumen"]} for f in fuentes],
            "parches_francia": {x["accion"]: x["n"] for x in n}, "en_marcha": _estado["en_marcha"],
            "proxima_comprobacion": proxima.isoformat() if proxima else "en las próximas horas",
            "nota": "Francia se actualiza sola cada mes con los cambios de la Arcom. España: los listados del MTDFP se vigilan y, si "
                    "cambian, se regeneran los datos (los avisos llegan a las cuentas de revisión)."}


# ---------- API ----------
@router.get("/api/radiodifusion/actualizacion")
async def estado_api():
    """De cuándo son los datos de radio FM/DAB+, cuándo se comprobaron las fuentes (Arcom, MTDFP), qué cambió y cuándo toca otra vez."""
    return await asyncio.to_thread(estado)


@router.post("/api/radiodifusion/actualizacion", status_code=202)
async def comprobar_ya(request: Request):
    """Comprueba ahora las fuentes (cuentas de revisión): tarda unos 20 minutos; el resultado se ve en GET y llega por push."""
    from .repetidor_propuestas import _revisor
    _revisor(request)
    if _estado["en_marcha"]:
        return {"en_marcha": True, "nota": "Ya hay una comprobación en marcha."}
    request.app.state.tarea_datos_radio = asyncio.create_task(comprobar(request.app.state.http))
    return {"en_marcha": True, "nota": "Comprobación en marcha (unos 20 minutos). Te aviso por push si hay cambios."}
