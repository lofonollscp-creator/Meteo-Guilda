"""Alertas para radioaficionado y salidas, sobre las notificaciones push que ya existen (push.py).

Cada persona (su cuenta de Guilda Work) elige qué le interesa y le llega a TODOS sus dispositivos con las notificaciones activadas:
  - tropo:    apertura de propagación troposférica VHF/UHF (super-refracción o conducto) en las próximas 24 h en un punto (su QTH).
  - hf:       mejora de HF (flujo solar alto y Kp bajo), tormenta geomagnética (Kp alto) o que se abra una banda concreta en su QTH (ahora o en 3 h).
  - satelite: aviso N minutos antes de cada paso de los satélites que elija (con elevación mínima) sobre su QTH.
  - meteo:    aviso oficial (AEMET) o un umbral propio (viento, racha, lluvia, oleaje, helada, calor, nieve) en su QTH u otro punto.
  - ruta:     lo mismo, pero en los puntos de una de sus rutas guardadas (rutas_guardadas.py).

Límites que pone la persona: un tope de avisos al día (entre todas sus alertas) y un horario de silencio (en su zona horaria); lo que cae en el
silencio no se manda y se vuelve a mirar después. Además, cada alerta avisa como mucho una vez al día (los pasos de satélite, una vez por paso).
Coste: se revisan cada 15 min solo las alertas de personas con algún dispositivo; las consultas se agrupan por lugar y se reutilizan las cachés
de la API (resumen 2 h, tropo 3 h, NOAA 15 min, avisos de AEMET 15 min).

Privacidad: se guardan el tipo, sus parámetros (lugar redondeado a ~1 km) y qué se envió (para el tope y no repetir; 30 días). Se borra con la
cuenta y sale en la descarga de datos."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from . import avisos as avisos_mod
from . import db, push, reglas, rutas_guardadas, ventanas
from .account import current

log = logging.getLogger("meteoguilda.alertas")
router = APIRouter()

MAX_ALERTAS = 24          # la app de iPhone crea una por umbral de cada lugar (rachas, helada, calor…); se agrupan por lugar, así que no cuestan más consultas
MAX_RUTA = 3
GUARDAR_ENVIOS_DIAS = 30
NIVELES_TROPO = {"normal": 0, "sub-refracción": 0, "super-refracción": 1, "conducto": 2}
# además de las de reglas.py: temperatura y nieve (salen del mismo resumen de modelos, sin consultas de más)
VARIABLES_EXTRA = {"helada": ("Helada", "°C", -20, 5), "calor": ("Calor", "°C", 25, 48), "nieve": ("Nieve en 24 h", "cm", 0.5, 100)}
VARIABLES_METEO = {**reglas.VARIABLES, **VARIABLES_EXTRA, "aviso": ("Aviso oficial", "nivel", 1, 3)}
POR_DEBAJO = {"helada"}               # saltan cuando la previsión BAJA hasta el umbral (la mínima ≤ umbral), no cuando lo supera
VariableMeteo = Literal["viento", "racha", "lluvia", "oleaje", "aviso", "helada", "calor", "nieve"]
BANDAS_HF = ("160 m", "80 m", "40 m", "30 m", "20 m", "17 m", "15 m", "12 m", "10 m")      # las que valora ventanas.hf
NOTA_BANDA = {"buena": 45, "abierta": 70}                                                  # las mismas notas que la rejilla de bandas de la app
COLOR = {1: "amarillo", 2: "naranja", 3: "rojo"}
TIPOS = {
    "tropo": "Apertura tropo VHF/UHF",
    "hf": "Condiciones de HF",
    "satelite": "Pasos de satélite",
    "meteo": "Tiempo en un lugar",
    "ruta": "Tiempo en una ruta guardada",
    "parte": "Parte del día",
    "actividad": "Buen momento para una actividad",
    "mar": "Buen mar para una actividad",
    "es": "Esporádica E abierta para ti (VHF)",
    "energia": "Mejores horas de luz y sol para mañana",
    "montana": "Nieve, cota, viento o aludes en una cumbre",
    "luz": "Precio de la luz (hora barata, umbral o resumen de mañana)",
}


# ---------- parámetros de cada tipo ----------
class _Lugar(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


class TropoP(_Lugar):
    nivel: Literal["super-refracción", "conducto"] = "super-refracción"


class HfP(BaseModel):
    modo: Literal["mejora", "tormenta", "banda"] = "mejora"
    sfi_min: float = Field(120, ge=60, le=300)
    kp_max: float = Field(3, ge=0, le=9)
    kp_min: float = Field(5, ge=1, le=9)
    # modo «banda»: avisa cuando esa banda está buena o abierta en el QTH ahora o en las próximas 3 h (por la luz del día y el estado solar)
    banda: str | None = Field(None, max_length=6)
    nivel: Literal["buena", "abierta"] = "buena"
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    nombre: str | None = Field(None, max_length=80)


class SateliteP(_Lugar):
    norad: list[int] = Field(min_length=1, max_length=5)
    min_el: float = Field(20, ge=0, le=90)
    antelacion_min: int = Field(10, ge=1, le=60)


class MeteoP(_Lugar):
    variable: VariableMeteo
    umbral: float


class RutaP(BaseModel):
    ruta_id: int
    variable: VariableMeteo
    umbral: float


class ParteP(_Lugar):
    hora: int = Field(7, ge=0, le=23)                 # hora local (zona de las preferencias) a partir de la que se manda
    actividades: bool = True                          # la mejor ventana de hoy entre las actividades (sin consultas de más)
    luz: bool = False                                 # el tramo de 2 h más barato de la luz hoy (PVPC)


class ActividadP(BaseModel):
    actividad_id: int                                 # una de las de mis_actividades.py (con su lugar): avisa una vez por franja que se abre en 36 h


class MarP(_Lugar):
    actividad: Literal["baño", "kayak", "paddle", "vela", "surf", "pesca"] = "baño"
    orientacion_mar: float | None = Field(None, ge=0, lt=360)       # hacia dónde queda el mar (la app la recibe del parte); sin ella, no se mira el terral


class EsP(_Lugar):
    banda: Literal["6m", "4m", "2m"] = "6m"              # avisa cuando hay una nube de Es en el salto desde tu QTH (spots reales de PSKReporter)


class EnergiaP(_Lugar):
    kwp: float = Field(0, ge=0, le=100)                  # 0 = sin placas: solo precio (PVPC)
    inclinacion: float = Field(30, ge=0, le=90)
    orientacion: float = Field(180, ge=0, lt=360)        # brújula: 180 = sur
    consumo_kwh: float = Field(2, gt=0, le=60)
    duracion_h: int = Field(2, ge=1, le=8)
    hora: int = Field(21, ge=0, le=23)                    # hora local a partir de la que manda la mejor franja de mañana (una vez al día)


class LuzP(BaseModel):
    modo: Literal["barata", "umbral", "manana"] = "barata"   # cuando empieza la franja más barata del día · precio ≤ umbral · resumen de mañana
    umbral: float = Field(0.10, gt=0, le=1)                  # €/kWh (modo umbral)
    duracion_h: int = Field(2, ge=1, le=6)                   # horas seguidas del bloque barato (barata y manana)
    hora: int = Field(21, ge=0, le=23)                       # hora peninsular desde la que se manda el resumen de mañana


class MontanaP(_Lugar):
    altitud: float | None = Field(None, ge=0, le=9000)   # de la cumbre; sin ella, la del terreno
    variable: Literal["nieve", "cota", "viento", "aludes"] = "nieve"
    umbral: float = 10                                   # nieve: cm en 24 h · cota: m (avisa si BAJA hasta ahí) · viento: racha km/h · aludes: nivel 1-5


MODELOS = {"tropo": TropoP, "hf": HfP, "satelite": SateliteP, "meteo": MeteoP, "ruta": RutaP, "parte": ParteP, "actividad": ActividadP, "mar": MarP, "es": EsP, "energia": EnergiaP, "montana": MontanaP, "luz": LuzP}
VENTANA_ACTIVIDAD_H = 36


class AlertaIn(BaseModel):
    tipo: Literal["tropo", "hf", "satelite", "meteo", "ruta", "parte", "actividad", "mar", "es", "energia", "montana", "luz"]
    nombre: str | None = Field(None, max_length=80)
    params: dict = Field(default_factory=dict)


class AlertaPatch(BaseModel):
    activa: bool | None = None
    nombre: str | None = Field(None, max_length=80)


class PrefsIn(BaseModel):
    max_dia: int | None = Field(None, ge=1, le=30)
    silencio_desde: int | None = Field(None, ge=0, le=23)
    silencio_hasta: int | None = Field(None, ge=0, le=23)
    zona: str | None = Field(None, max_length=60)
    sin_silencio: bool = False


def validar(tipo: str, params: dict, sub: str | None = None) -> dict:
    """Parámetros limpios de una alerta (422 con un texto claro si no valen)."""
    try:
        p = MODELOS[tipo](**params).model_dump()
    except ValidationError as e:
        err = e.errors()[0]
        raise HTTPException(422, f"Parámetro «{'.'.join(map(str, err['loc'])) or tipo}» no válido: {err['msg']}") from e
    if tipo == "hf":
        if p["modo"] == "banda":
            b = (p.get("banda") or "").replace(" ", "").lower().removesuffix("m")
            p["banda"] = f"{b} m" if f"{b} m" in BANDAS_HF else None
            if not p["banda"]:
                raise HTTPException(422, "Banda no válida: " + ", ".join(BANDAS_HF))
            if p.get("lat") is None or p.get("lon") is None:
                raise HTTPException(422, "Para avisar de una banda hace falta el lugar (lat y lon): la apertura depende de la luz del día allí")
        else:
            p = {k: p[k] for k in ("modo", "sfi_min", "kp_max", "kp_min")}       # como antes: sin lugar
    if p.get("lat") is not None:
        p["lat"], p["lon"] = round(p["lat"], 2), round(p["lon"], 2)
        p["nombre"] = (p.get("nombre") or "").strip() or None
    if tipo in ("meteo", "ruta"):
        nom, unidad, lo, hi = VARIABLES_METEO[p["variable"]]
        if not (lo <= p["umbral"] <= hi):
            raise HTTPException(422, f"El umbral de {nom.lower()} debe estar entre {lo:g} y {hi:g} {unidad}")
    if tipo == "ruta" and sub is not None and not rutas_guardadas.una(sub, p["ruta_id"]):
        raise HTTPException(404, "No existe esa ruta guardada")
    if tipo == "satelite":
        p["norad"] = sorted(set(p["norad"]))
    if tipo == "actividad" and sub is not None:
        from . import mis_actividades
        a = mis_actividades.una(sub, p["actividad_id"])
        if not a:
            raise HTTPException(404, "No existe esa actividad")
        if not a["lugar"]:
            raise HTTPException(422, "Para avisarte, la actividad necesita su lugar")
    return p


# ---------- preferencias: tope diario y silencio ----------
DEF_PREFS = {"max_dia": 6, "silencio_desde": None, "silencio_hasta": None, "zona": "Europe/Madrid"}


def prefs_de(sub: str) -> dict:
    with db.pool().connection() as con:
        r = con.execute("SELECT max_dia, silencio_desde, silencio_hasta, zona FROM alertas_prefs WHERE sub = %s", [sub]).fetchone()
    return {**DEF_PREFS, **(r or {})}


def _zona(p: dict) -> ZoneInfo:
    try:
        return ZoneInfo(p.get("zona") or "Europe/Madrid")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Europe/Madrid")


def en_silencio(p: dict, cuando: datetime) -> bool:
    d, h = p.get("silencio_desde"), p.get("silencio_hasta")
    if d is None or h is None or d == h:
        return False
    hora = cuando.astimezone(_zona(p)).hour
    return d <= hora < h if d < h else (hora >= d or hora < h)        # 23→7 cruza la medianoche


def inicio_del_dia(p: dict, ahora: datetime) -> datetime:
    local = ahora.astimezone(_zona(p))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def enviadas_hoy(sub: str, p: dict, ahora: datetime) -> int:
    with db.pool().connection() as con:
        return con.execute("SELECT count(*) AS n FROM alertas_envios WHERE sub = %s AND cuando >= %s", [sub, inicio_del_dia(p, ahora)]).fetchone()["n"]


# ---------- fuentes de datos (inyectables en las pruebas) ----------
@dataclass
class Fuentes:
    resumen: Callable[[float, float], Awaitable[dict]]
    mar: Callable[[float, float], Awaitable[dict]]
    tropo: Callable[[float, float], Awaitable[dict]]
    solar: Callable[[], Awaitable[dict]]
    pasos: Callable[[float, float, list[int], float, float], Awaitable[list[dict]]]
    avisos: Callable[[], Awaitable[list[dict] | None]]
    ensemble: Callable[[float, float], Awaitable[dict | None]] | None = None
    es: Callable[[str], Awaitable[dict]] | None = None
    energia: Callable[[float, float, float, float, float], Awaitable[dict]] | None = None
    precios: Callable[[], Awaitable[list[dict] | None]] | None = None                # PVPC de hoy y mañana (energia.precios), para las alertas de luz
    montana: Callable[[float, float, float | None], Awaitable[dict]] | None = None   # parte de montaña (montana.parte): lat, lon, altitud   # sol y PVPC (energia.datos): lat, lon, kwp, inclinación, orientación          # recepciones de PSKReporter por banda (es_vhf.spots, compartidas)


class _Memo:
    """Una ronda de revisión: cada consulta (mismo lugar, misma fuente) se hace una sola vez."""

    def __init__(self, f: Fuentes):
        self.f, self.c = f, {}

    async def get(self, nombre: str, *args):
        k = (nombre, *[tuple(a) if isinstance(a, list) else a for a in args])
        if k not in self.c:
            try:
                self.c[k] = ("ok", await getattr(self.f, nombre)(*args))
            except Exception as e:  # noqa: BLE001  (una fuente caída no para las demás alertas)
                log.warning("alertas: fuente %s%s: %s", nombre, args, e)
                self.c[k] = ("error", e)
        estado, v = self.c[k]
        if estado == "error":
            raise RuntimeError(f"Fuente {nombre} no disponible")
        return v


def _hora_local(iso: str, p: dict) -> str:
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(_zona(p)).strftime("%H:%M")
    except ValueError:
        return iso[11:16]


def _rumbo(az: float | None) -> str:
    if az is None:
        return ""
    return ["N", "NE", "E", "SE", "S", "SO", "O", "NO"][int(((az % 360) + 22.5) // 45) % 8]


async def _valor_meteo(memo: _Memo, variable: str, lat: float, lon: float) -> tuple[float | None, str | None, dict | None]:
    """(valor, hora, aviso) en un punto: para 'aviso', el aviso oficial de mayor nivel; si no, el máximo previsto en 24 h."""
    if variable == "aviso":
        lista = await memo.get("avisos")
        if lista is None:
            return None, None, None
        av = avisos_mod.para_punto(lista, lat, lon)["avisos"]
        return (float(av[0]["nivel"]), av[0].get("desde"), av[0]) if av else (0.0, None, None)
    if variable == "oleaje":
        v, h = reglas.valor_previsto(variable, None, await memo.get("mar", lat, lon))
    elif variable in VARIABLES_EXTRA:
        v, h = valor_extra(variable, await memo.get("resumen", lat, lon))
    else:
        v, h = reglas.valor_previsto(variable, await memo.get("resumen", lat, lon), None)
    return v, h, None


def valor_extra(variable: str, resumen: dict | None) -> tuple[float | None, str | None]:
    """Helada: la mínima de 24 h (el modelo más frío); calor: la máxima (el más cálido); nieve: la suma de 24 h (media entre modelos, cm)."""
    pasos = ((resumen or {}).get("steps") or [])[:8]
    if variable == "nieve":
        v = [(p.get("snowfall") or {}).get("mean") for p in pasos]
        return (round(sum(x for x in v if x), 1), pasos[0]["time"]) if pasos else (None, None)
    t = [p.get("temperature_2m") or {} for p in pasos]
    k, elige = ("min", min) if variable == "helada" else ("max", max)
    cand = [(x.get(k, x.get("mean")), p["time"]) for x, p in zip(t, pasos) if x.get(k, x.get("mean")) is not None]
    return elige(cand, key=lambda c: c[0]) if cand else (None, None)


def supera(variable: str, valor: float | None, umbral: float) -> bool:
    if valor is None:
        return False
    return valor <= umbral if variable in POR_DEBAJO else valor >= umbral


def peor(variable: str, a: float, b: float) -> bool:
    """¿`a` es peor (más extremo) que `b` para esta variable?"""
    return a < b if variable in POR_DEBAJO else a > b


def mensaje_meteo(variable: str, valor: float, hora: str | None, umbral: float, nombre: str | None) -> tuple[str, str]:
    if variable in reglas.VARIABLES:
        return reglas.mensaje(variable, valor, hora, umbral, nombre)
    nom, unidad = VARIABLES_EXTRA[variable][:2]
    lugar = f" · {nombre}" if nombre else ""
    cuando = f" hacia las {hora[11:16]}" if hora and variable != "nieve" else ""
    if variable == "helada":
        return f"Helada prevista{lugar}", f"Mínima de {valor:g} {unidad}{cuando} (tu umbral: {umbral:g} {unidad}). Próximas 24 h."
    if variable == "calor":
        return f"Calor{lugar}", f"Máxima de {valor:g} {unidad}{cuando} (tu umbral: {umbral:g} {unidad}). Próximas 24 h."
    return f"Nieve prevista{lugar}", f"Se prevén {valor:g} {unidad} de nieve (tu umbral: {umbral:g} {unidad}). Próximas 24 h."


def _puntos_ruta(w: list[dict], n: int = 4) -> list[dict]:
    """Hasta n puntos repartidos (siempre el primero y el último) para no gastar consultas de más."""
    if len(w) <= n:
        return w
    idx = sorted({round(i * (len(w) - 1) / (n - 1)) for i in range(n)})
    return [w[i] for i in idx]


async def evaluar(a: dict, memo: _Memo, p: dict, ahora: datetime, sub: str | None = None) -> list[dict]:
    """Avisos que tocaría mandar ahora para una alerta: [{clave, titulo, cuerpo, url, cuando, valor}]. No envía nada."""
    t, q, aid = a["tipo"], a["params"], a["id"]
    dia = ahora.astimezone(_zona(p)).strftime("%Y-%m-%d")
    lugar = f" · {q['nombre']}" if q.get("nombre") else ""
    if t == "tropo":
        serie = (await memo.get("tropo", q["lat"], q["lon"])).get("serie") or []
        objetivo = NIVELES_TROPO[q["nivel"]]
        buenas = [s for s in serie[:24] if NIVELES_TROPO.get(s["cat"], 0) >= objetivo]
        if not buenas:
            return []
        mejor = min(buenas, key=lambda s: s["gradient"])
        return [{"clave": f"tropo:{aid}:{dia}", "titulo": f"Apertura tropo VHF/UHF prevista{lugar}", "valor": mejor["gradient"],
                 "cuerpo": f"{mejor['cat'].capitalize()} hacia las {mejor['time'][11:16]} (gradiente {mejor['gradient']} N/km). Indicador orientativo de los modelos.",
                 "url": "/#/radio", "cuando": ahora}]
    if t == "es":
        if memo.f.es is None:
            return []
        from . import es_vhf
        banda = q["banda"]
        c = await memo.get("es", banda)
        otras = None
        if banda != "2m":
            try:
                otras = {"2m": (await memo.get("es", "2m"))["lista"]}
            except RuntimeError:
                otras = None
        r = es_vhf.analizar(c["lista"], banda, q["lat"], q["lon"], ahora.timestamp(), otras)
        if r["estado"] != "abierta":
            return []
        n = next((x for x in r["nubes"] if x["alcanzable"]), None)
        hacia = f" hacia el {n['rumbo_texto']}" if n else ""
        franja = ahora.astimezone(_zona(p)).hour // 3                # como mucho un aviso cada 3 h por alerta
        return [{"clave": f"es:{aid}:{dia}:{franja}", "titulo": f"Se abre {banda} por esporádica E{hacia}{lugar}", "cuerpo": r["frase"],
                 "url": "/#/radio", "cuando": ahora, "valor": r["spots_es"]}]
    if t == "montana":
        if memo.f.montana is None:
            return []
        r = await memo.get("montana", q["lat"], q["lon"], q.get("altitud"))
        hs, v, u = (r.get("horas") or [])[:24], q["variable"], q["umbral"]
        alt = f" ({r['altitud_m']} m)" if r.get("altitud_m") is not None else ""
        if v == "nieve":
            val = round(sum(x["nieve_cm"] or 0 for x in hs), 1)
            if val < u:
                return []
            titulo, cuerpo = f"Nieve en la montaña{lugar}", f"~{val:g} cm de nieve nueva en las próximas 24 h{alt} (tu umbral: {u:g} cm)."
        elif v == "cota":
            cotas = [x for x in hs if x["cota_nieve_m"] is not None]
            if not cotas or min(x["cota_nieve_m"] for x in cotas) > u:
                return []
            x = min(cotas, key=lambda c: c["cota_nieve_m"])
            val = x["cota_nieve_m"]
            titulo, cuerpo = f"Cota de nieve baja{lugar}", f"Cota de nieve hasta ~{val} m hacia las {x['hora'][11:16]} (tu umbral: {u:g} m)."
        elif v == "viento":
            rs = [x for x in hs if x["racha_kmh"] is not None]
            if not rs or max(x["racha_kmh"] for x in rs) < u:
                return []
            x = max(rs, key=lambda c: c["racha_kmh"])
            val = x["racha_kmh"]
            titulo, cuerpo = f"Viento fuerte en la cumbre{lugar}", f"Rachas de {val} km/h del {x['viento_dir'] or '—'} hacia las {x['hora'][11:16]}{alt} (tu umbral: {u:g} km/h)."
        else:
            al = r.get("aludes") or {}
            val = al.get("nivel")
            if not val or val < u:
                return []
            titulo, cuerpo = f"Peligro de aludes {val} – {al.get('nivel_texto')}{lugar}", f"Boletín de AEMET ({al.get('zona')}): nivel {val}. Léelo entero antes de salir."
        return [{"clave": f"montana:{aid}:{dia}", "titulo": titulo, "cuerpo": cuerpo, "url": "/#/forecast", "cuando": ahora, "valor": val}]
    if t == "luz":
        if memo.f.precios is None:
            return []
        from . import luz_historico
        av = luz_historico.aviso(q["modo"], q["umbral"], q["hora"], q["duracion_h"], await memo.get("precios"), ahora)
        if not av:
            return []
        return [{"clave": f"luz:{aid}:{dia}", "titulo": av["titulo"], "cuerpo": av["cuerpo"], "url": "/#/forecast", "cuando": ahora, "valor": av["valor"]}]
    if t == "energia":
        if memo.f.energia is None or ahora.astimezone(_zona(p)).hour < q["hora"]:
            return []
        from . import energia
        d = await memo.get("energia", q["lat"], q["lon"], q["kwp"], q["inclinacion"], q["orientacion"])
        manana = (ahora.astimezone(_zona(p)) + timedelta(days=1)).strftime("%Y-%m-%d")
        hs = [x for x in energia.horas(d["rad"], d["precios"], q, ahora) if x["hora"][:10] == manana]
        vs = energia.ventanas(hs, q["consumo_kwh"], q["duracion_h"], 1) if hs else []
        if not vs or (vs[0]["coste_eur"] is None and not vs[0]["solar_pct"]):
            return []
        w = vs[0]
        extra = [x for x in ((f"placas ~{w['solar_pct']} %" if q["kwp"] and w["solar_pct"] else None),
                             (f"luz a {w['precio_medio_eur_kwh']:.3f} €/kWh".replace(".", ",") if w["precio_medio_eur_kwh"] is not None else None),
                             (f"~{w['coste_eur']:.2f} €".replace(".", ",") if w["coste_eur"] is not None else None)) if x]
        return [{"clave": f"energia:{aid}:{dia}", "titulo": f"Mañana, mejor de {w['desde'][11:16]} a {w['hasta'][11:16]}{lugar}", "url": "/#/forecast", "cuando": ahora,
                 "cuerpo": f"Para {q['consumo_kwh']:g} kWh en {q['duracion_h']} h: " + ", ".join(extra) + ".", "valor": w["coste_eur"] if w["coste_eur"] is not None else w["solar_pct"]}]
    if t == "hf":
        s = await memo.get("solar")
        kp, sfi = s.get("kp"), s.get("sfi")
        if q["modo"] == "banda":
            minimo = NOTA_BANDA[q["nivel"]]
            for k in range(4):                                      # ahora y cada hora de las 3 siguientes
                cuando = ahora + timedelta(hours=k)
                h = ventanas.hf(ventanas.luz(cuando, q["lat"], q["lon"]), kp, sfi)
                if q["banda"] in h["bandas"] and h["nota"] >= minimo:
                    estado = "abierta" if h["nota"] >= NOTA_BANDA["abierta"] else "buena"
                    titulo = f"{q['banda']} está {estado} ahora" if k == 0 else f"{q['banda']} se abre hacia las {cuando.astimezone(_zona(p)).strftime('%H:00')}"
                    return [{"clave": f"hfb:{aid}:{dia}", "titulo": titulo + lugar, "valor": h["nota"], "url": "/#/radio", "cuando": ahora,
                             "cuerpo": f"{h['motivo']}. Flujo solar {sfi if sfi is not None else '—'}, Kp {kp if kp is not None else '—'}. Orientativo (no es VOACAP)."}]
            return []
        if q["modo"] == "tormenta":
            if kp is None or kp < q["kp_min"]:
                return []
            return [{"clave": f"hf:{aid}:{dia}", "titulo": f"Tormenta geomagnética: Kp {kp:g}", "valor": kp, "url": "/#/radio", "cuando": ahora,
                     "cuerpo": "HF degradado, sobre todo en rutas polares; buen momento para VHF (posible aurora en el norte)."}]
        if kp is None or sfi is None or sfi < q["sfi_min"] or kp > q["kp_max"]:
            return []
        return [{"clave": f"hf:{aid}:{dia}", "titulo": "Buenas condiciones de HF", "valor": sfi, "url": "/#/radio", "cuando": ahora,
                 "cuerpo": f"Flujo solar {sfi:g} y Kp {kp:g}: " + ("buenas aperturas en 15, 12 y 10 m." if sfi >= 150 else "20 m fiable y 15 m a ratos.")}]
    if t == "satelite":
        pasos = await memo.get("pasos", q["lat"], q["lon"], q["norad"], 3.0, q["min_el"])
        out = []
        for ps in pasos:
            aos = datetime.fromisoformat(ps["aos"])
            if aos <= ahora + timedelta(minutes=1):
                continue
            cuando = max(ahora, aos - timedelta(minutes=q["antelacion_min"]))
            out.append({"clave": f"sat:{aid}:{ps['norad']}:{aos:%Y%m%d%H%M}", "titulo": f"Paso de {ps['satelite']} a las {_hora_local(ps['aos'], p)}",
                        "cuerpo": f"Máx. {ps['max_el']}° · sale por el {_rumbo(ps.get('aos_az'))} · {round(ps['duracion_s'] / 60)} min{lugar}",
                        "url": "/#/radio/satelites", "cuando": cuando, "valor": ps["max_el"]})
        return out
    if t == "meteo":
        v, hora, av = await _valor_meteo(memo, q["variable"], q["lat"], q["lon"])
        if not supera(q["variable"], v, q["umbral"]):
            return []
        if q["variable"] == "aviso":
            return [{"clave": f"meteo:{aid}:{dia}:{av['evento']}", "titulo": f"Aviso {COLOR.get(av['nivel'], 'amarillo')}: {av['evento']}{lugar}",
                     "cuerpo": f"{av['zona']}" + (f" · hasta {_hora_local(av['hasta'], p)}" if av.get("hasta") else "") + ". Fuente: AEMET.",
                     "url": "/#/forecast", "cuando": ahora, "valor": v}]
        titulo, cuerpo = mensaje_meteo(q["variable"], v, hora, q["umbral"], q.get("nombre"))
        return [{"clave": f"meteo:{aid}:{dia}", "titulo": titulo, "cuerpo": cuerpo, "url": "/#/forecast", "cuando": ahora, "valor": v}]
    if t == "parte":
        if ahora.astimezone(_zona(p)).hour < q["hora"]:
            return []
        return [await parte(memo, q, p, ahora, f"parte:{aid}:{dia}")]
    if t == "actividad":
        from . import mis_actividades
        act = mis_actividades.una(sub, q["actividad_id"]) if sub else None
        if not act or not act["lugar"]:
            return []
        lu = act["lugar"]
        v = mis_actividades.ventanas(await memo.get("resumen", lu["lat"], lu["lon"]), act, ahora)
        w = v["proxima"]
        if not w or datetime.fromisoformat(w["desde_utc"]) > ahora + timedelta(hours=VENTANA_ACTIVIDAD_H):
            return []
        donde = f" en {lu['nombre']}" if lu.get("nombre") else ""
        hoy = datetime.fromisoformat(w["desde_utc"]).astimezone(_zona(p)).date() == ahora.astimezone(_zona(p)).date()
        cuando = ("hoy" if hoy else w["dia"]) + f" de {w['desde'][11:16]} a {w['hasta'][11:16]}"
        extra = [x for x in ((f"{w['temp_c'][0]}–{w['temp_c'][1]} °C" if w.get("temp_c") else None),
                             (f"rachas hasta {w['racha_max_kmh']} km/h" if w.get("racha_max_kmh") is not None else None),
                             (f"{w['prob_lluvia_max_pct']} % de modelos con lluvia" if w.get("prob_lluvia_max_pct") else "sin lluvia")) if x]
        return [{"clave": f"act:{aid}:{w['desde_utc'][:13]}", "titulo": f"Buen momento: {act['nombre']}{donde}", "url": "/#/forecast", "cuando": ahora,
                 "cuerpo": f"{cuando.capitalize()}: se cumplen todos tus límites (" + ", ".join(extra) + ").", "valor": w["horas"]}]
    if t == "mar":
        from . import mar_parte
        marine = await memo.get("mar", q["lat"], q["lon"])
        try:
            resumen = await memo.get("resumen", q["lat"], q["lon"])
        except RuntimeError:
            resumen = None
        r = mar_parte.construir(marine, resumen, q["actividad"], q.get("orientacion_mar"))
        if not r.get("hay_mar") or not r["ventanas"] or not r["horas"]:
            return []
        w = r["ventanas"][0]
        if datetime.fromisoformat(w["desde"]) - datetime.fromisoformat(r["horas"][0]["hora"]) > timedelta(hours=24):
            return []
        return [{"clave": f"mar:{aid}:{w['desde'][:13]}", "titulo": f"Buen mar para {r['nombre'].lower()}{lugar}", "url": "/#/forecast", "cuando": ahora, "valor": w["horas"],
                 "cuerpo": f"{w['desde'][8:10]}/{w['desde'][5:7]} de {w['desde'][11:16]} a {w['hasta'][11:16]}: olas "
                           + (f"{w['ola_m'][0]:.1f}–{w['ola_m'][1]:.1f} m" if w.get("ola_m") else "—")
                           + (f", rachas hasta {w['racha_max_kmh']} km/h" if w.get("racha_max_kmh") is not None else "") + f", bandera orientativa {w['bandera']}."}]
    if t == "ruta":
        ruta = rutas_guardadas.una(sub, q["ruta_id"]) if sub else None
        if not ruta:
            return []
        malo = None
        for i, w in enumerate(_puntos_ruta(ruta["waypoints"])):
            try:
                v, hora, av = await _valor_meteo(memo, q["variable"], round(w["lat"], 2), round(w["lon"], 2))
            except RuntimeError:
                continue
            if v is not None and (malo is None or peor(q["variable"], v, malo[0])):
                malo = (v, hora, av, w.get("nombre") or ("salida" if i == 0 else f"punto {i + 1}"))
        if not malo or not supera(q["variable"], malo[0], q["umbral"]):
            return []
        v, hora, av, donde = malo
        nom, unidad = VARIABLES_METEO[q["variable"]][:2]
        if q["variable"] == "aviso":
            cuerpo = f"Aviso {COLOR.get(av['nivel'], 'amarillo')} de {av['evento']} cerca de {donde} ({av['zona']}). Fuente: AEMET."
        else:
            cuerpo = f"Se prevén {v:g} {unidad} cerca de {donde}" + (f" hacia las {hora[11:16]}" if hora and q["variable"] not in ("lluvia", "nieve") else "") + f" (tu umbral: {q['umbral']:g} {unidad}). Próximas 24 h."
        sentido = "por debajo de" if q["variable"] in POR_DEBAJO else "por encima de"
        return [{"clave": f"ruta:{aid}:{dia}", "titulo": f"Ruta «{ruta['nombre']}»: {nom.lower()} {sentido} tu umbral", "cuerpo": cuerpo,
                 "url": "/#/routes", "cuando": ahora, "valor": v}]
    return []


def mejor_actividad_hoy(resumen: dict, hoy: str) -> str | None:
    """La actividad con la ventana mejor puntuada que empieza hoy: «mejor para ciclismo de 10:00 a 13:00 (86/100)»."""
    from . import activities
    mejor = None
    for a in activities.ACTIVITIES:
        try:
            v = (activities.plan(resumen, a, 65, 3).get("ventanas") or [])
        except Exception:  # noqa: BLE001
            continue
        for w in v:
            if w["desde"][:10] == hoy and (mejor is None or w["puntuacion"] > mejor[1]["puntuacion"]):
                mejor = (activities.ACTIVITIES[a]["label"], w)
    if not mejor:
        return None
    n, w = mejor
    return f"mejor para {n.lower()} de {w['desde'][11:16]} a {w['hasta'][11:16]} ({w['puntuacion']}/100)"


def luz_barata_hoy(lista: list[dict] | None, ahora: datetime, duracion_h: int = 2) -> str | None:
    """Las `duracion_h` horas seguidas más baratas que quedan hoy: «luz más barata de 14:00 a 16:00 (0,08 €/kWh)»."""
    from . import energia
    if not lista:
        return None
    px = energia.proximas(lista, ahora)
    hoy = [h for h in px["horas"] if h["hora"][:10] == (px["horas"][0]["hora"][:10] if px["horas"] else "")]
    b = energia.bloque_mas_barato(hoy, duracion_h, 24)
    if not b:
        return None
    return f"luz más barata de {b['desde'][11:16]} a {b['hasta'][11:16]} ({b['eur_kwh']:.2f} €/kWh)".replace(".", ",")


async def parte(memo: _Memo, q: dict, p: dict, ahora: datetime, clave: str) -> dict:
    """«Parte del día»: las próximas 24 h del lugar en una notificación (por reglas, sin IA): mínima y máxima, lluvia con su probabilidad
    (conjuntos), racha máxima, el aviso oficial más alto y el estado de la HF. Lo que no esté disponible se omite."""
    nombre = q.get("nombre") or "tu lugar"
    trozos = []
    try:
        steps = (await memo.get("resumen", q["lat"], q["lon"])).get("steps", [])[:8]
        ts = [s["temperature_2m"]["mean"] for s in steps if s.get("temperature_2m")]
        lluvia = sum((s.get("precipitation") or {}).get("mean", 0) for s in steps)
        racha = max(((s.get("wind_gusts_10m") or {}).get("max", 0) for s in steps), default=0) * 3.6       # el resumen viene en m/s
        if ts:
            trozos.append(f"{min(ts):.0f}–{max(ts):.0f} °C")
        prob = None
        if memo.f.ensemble is not None:
            try:
                e = await memo.get("ensemble", q["lat"], q["lon"])
                ps = [x["lluvia"]["p_02"] for x in (e or {}).get("pasos", [])[:8] if (x.get("lluvia") or {}).get("p_02") is not None]
                prob = max(ps) if ps else None
            except RuntimeError:
                pass
        trozos.append(("sin lluvia" if lluvia < 0.2 else f"lluvia {lluvia:.1f} mm") + (f" (prob. {prob} %)" if prob is not None and (prob >= 10 or lluvia >= 0.2) else ""))
        trozos.append(f"racha {racha:.0f} km/h")
    except RuntimeError:
        trozos.append("previsión no disponible ahora")
    try:
        v, _, av = await _valor_meteo(memo, "aviso", q["lat"], q["lon"])
        if av:
            trozos.append(f"aviso {COLOR.get(av['nivel'], 'amarillo')} de {av['evento'].lower()}")
    except RuntimeError:
        pass
    if q.get("actividades", True):
        try:
            m = mejor_actividad_hoy(await memo.get("resumen", q["lat"], q["lon"]), ahora.astimezone(_zona(p)).strftime("%Y-%m-%d"))
            if m:
                trozos.append(m)
        except RuntimeError:
            pass
    if q.get("luz") and memo.f.precios is not None:
        try:
            m = luz_barata_hoy(await memo.get("precios"), ahora)
            if m:
                trozos.append(m)
        except RuntimeError:
            pass
    try:
        s = await memo.get("solar")
        if s.get("kp") is not None:
            trozos.append(f"HF: Kp {s['kp']:g}" + (f", flujo {s['sfi']:g}" if s.get("sfi") is not None else ""))
    except RuntimeError:
        pass
    return {"clave": clave, "titulo": f"Tu día en {nombre}", "cuerpo": "Próximas 24 h: " + " · ".join(trozos) + ".", "url": "/#/forecast", "cuando": ahora, "valor": 0}


def entregar(sub: str, a: dict, d: dict, p: dict, ahora: datetime, endpoints: list[str]) -> str:
    """Pone el aviso en la cola de cada dispositivo de la persona. Devuelve 'ok', 'silencio', 'tope', 'repetida' o 'sin_dispositivos'."""
    if not endpoints:
        return "sin_dispositivos"
    if en_silencio(p, d["cuando"]):
        return "silencio"
    with db.pool().connection() as con:
        with con.transaction():
            if con.execute("SELECT 1 FROM alertas_envios WHERE sub = %s AND clave = %s", [sub, d["clave"]]).fetchone():
                return "repetida"
            if con.execute("SELECT count(*) AS n FROM alertas_envios WHERE sub = %s AND cuando >= %s", [sub, inicio_del_dia(p, ahora)]).fetchone()["n"] >= p["max_dia"]:
                return "tope"
            con.execute("INSERT INTO alertas_envios (sub, clave, cuando, titulo) VALUES (%s,%s,%s,%s)", [sub, d["clave"], ahora, d["titulo"][:120]])
            for e in endpoints:
                push.encolar(con, e, d["titulo"], d["cuerpo"], d["url"], d["cuando"], "al:" + d["clave"][:80])
            con.execute("UPDATE alertas SET ultima = %s WHERE id = %s", [ahora, a["id"]])
    return "ok"


async def revisar(f: Fuentes, ahora: datetime | None = None) -> dict:
    """Revisa todas las alertas activas de personas con algún dispositivo. Devuelve el recuento por resultado."""
    ahora = ahora or datetime.now(timezone.utc)
    with db.pool().connection() as con:
        filas = con.execute("SELECT a.id, a.sub, a.tipo, a.nombre, a.params FROM alertas a WHERE a.activa AND EXISTS (SELECT 1 FROM push_subs s WHERE s.sub = a.sub) "
                            "ORDER BY a.sub, a.id").fetchall()
        devs: dict[str, list[str]] = {}
        for r in con.execute("SELECT sub, endpoint FROM push_subs WHERE sub IN (SELECT DISTINCT sub FROM alertas WHERE activa)").fetchall():
            devs.setdefault(r["sub"], []).append(r["endpoint"])
        con.execute("DELETE FROM alertas_envios WHERE cuando < %s", [ahora - timedelta(days=GUARDAR_ENVIOS_DIAS)])
    memo, cuenta, prefs = _Memo(f), {}, {}
    for a in filas:
        p = prefs.get(a["sub"]) or prefs.setdefault(a["sub"], await asyncio.to_thread(prefs_de, a["sub"]))
        try:
            disparos = await evaluar(a, memo, p, ahora, a["sub"])
        except Exception as e:  # noqa: BLE001
            log.warning("alerta %s: %s", a["id"], e)
            cuenta["error"] = cuenta.get("error", 0) + 1
            continue
        for d in disparos:
            r = await asyncio.to_thread(entregar, a["sub"], a, d, p, ahora, devs.get(a["sub"], []))
            cuenta[r] = cuenta.get(r, 0) + 1
    return cuenta


# ---------- API ----------
def _vista(a: dict) -> dict:
    return {"id": a["id"], "tipo": a["tipo"], "tipo_texto": TIPOS.get(a["tipo"], a["tipo"]), "nombre": a["nombre"], "params": a["params"], "activa": a["activa"],
            "ultima": a["ultima"].isoformat() if a.get("ultima") else None}


def de_persona(sub: str) -> dict:
    with db.pool().connection() as con:
        filas = con.execute("SELECT * FROM alertas WHERE sub = %s ORDER BY id", [sub]).fetchall()
        env = con.execute("SELECT clave, cuando, titulo FROM alertas_envios WHERE sub = %s ORDER BY cuando DESC LIMIT 20", [sub]).fetchall()
        n = con.execute("SELECT count(*) AS n FROM push_subs WHERE sub = %s", [sub]).fetchone()["n"]
    return {"alertas": [_vista(a) for a in filas], "ultimos_envios": [{"titulo": e["titulo"], "cuando": e["cuando"].isoformat()} for e in env], "dispositivos": n}


def catalogo() -> dict:
    return {"tipos": TIPOS, "variables": {k: {"nombre": v[0], "unidad": v[1], "min": v[2], "max": v[3]} for k, v in VARIABLES_METEO.items()},
            "niveles_tropo": ["super-refracción", "conducto"], "bandas_hf": list(BANDAS_HF), "maximo": MAX_ALERTAS, "maximo_ruta": MAX_RUTA,
            "parametros": {"tropo": "lat, lon, nombre?, nivel (super-refracción | conducto)", "hf": "modo (mejora | tormenta | banda), sfi_min (60-300), kp_max (0-9), kp_min (1-9, para tormenta); "
                                 "para banda: banda (160 m … 10 m), nivel (buena | abierta), lat, lon, nombre?",
                           "satelite": "norad (1-5 identificadores), lat, lon, nombre?, min_el (0-90°), antelacion_min (1-60)",
                           "meteo": "lat, lon, nombre?, variable (viento | racha | lluvia | oleaje | helada | calor | nieve | aviso), umbral (helada: salta si la mínima "
                                    "baja hasta él, °C; calor °C; nieve cm en 24 h; aviso: nivel 1-3)",
                           "ruta": "ruta_id (de /api/rutas), variable, umbral",
                           "parte": "lat, lon, nombre?, hora (0-23, hora local a partir de la que se manda; una vez al día), actividades (sí: la mejor ventana de hoy), luz (sí: las 2 h más baratas de hoy)",
                           "mar": "lat, lon, nombre?, actividad (baño | kayak | paddle | vela | surf | pesca), orientacion_mar? (grados hacia el mar): "
                                  "avisa una vez por franja buena de día que empiece en las próximas 24 h",
                           "montana": "lat, lon, nombre?, altitud? (de la cumbre), variable (nieve: cm en 24 h | cota: m, avisa si la cota de nieve baja "
                                      "hasta ahí | viento: racha km/h | aludes: nivel 1-5 del boletín de AEMET, Pirineo), umbral; una vez al día",
                           "energia": "lat, lon, nombre?, kwp (0 = sin placas), inclinacion, orientacion (180 = sur), consumo_kwh, duracion_h, hora (0-23): "
                                      "una vez al día, a partir de esa hora, la mejor franja de mañana (PVPC y sol)",
                           "luz": "modo (barata: cuando empieza el bloque más barato del día | umbral: cuando el precio baja hasta umbral €/kWh | "
                                  "manana: resumen de los precios de mañana desde la hora indicada), umbral (€/kWh, 0.10), duracion_h (1-6, bloque), "
                                  "hora (0-23, resumen); PVPC peninsular, una vez al día",
                           "es": "lat, lon, nombre?, banda (6m | 4m | 2m): avisa (como mucho cada 3 h) cuando PSKReporter ve esporádica E en el salto desde tu QTH",
                           "actividad": "actividad_id (de /api/actividades, con lugar guardado): avisa una vez por franja buena que empiece en las próximas 36 h"}}


@router.get("/api/alertas")
def lista(request: Request):
    """Tus alertas de radio y salidas, tus límites (tope diario y silencio), lo último enviado y cuántos dispositivos las reciben."""
    sub = current(request)["sub"]
    p = prefs_de(sub)
    return {**de_persona(sub), "prefs": p, "enviadas_hoy": enviadas_hoy(sub, p, datetime.now(timezone.utc)), **catalogo()}


@router.put("/api/alertas/prefs")
def poner_prefs(request: Request, b: PrefsIn):
    """Tope de avisos al día (1-30) y horario de silencio (horas 0-23 en tu zona; `sin_silencio=true` lo quita)."""
    sub = current(request)["sub"]
    p = prefs_de(sub)
    if b.zona is not None:
        try:
            ZoneInfo(b.zona)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise HTTPException(422, "Zona horaria desconocida (p. ej. Europe/Madrid)") from e
        p["zona"] = b.zona
    if b.max_dia is not None:
        p["max_dia"] = b.max_dia
    if b.sin_silencio:
        p["silencio_desde"] = p["silencio_hasta"] = None
    elif b.silencio_desde is not None or b.silencio_hasta is not None:
        if b.silencio_desde is None or b.silencio_hasta is None:
            raise HTTPException(422, "Indica el principio y el final del silencio")
        p["silencio_desde"], p["silencio_hasta"] = b.silencio_desde, b.silencio_hasta
    with db.pool().connection() as con:
        con.execute("INSERT INTO alertas_prefs (sub, max_dia, silencio_desde, silencio_hasta, zona) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (sub) DO UPDATE SET "
                    "max_dia = EXCLUDED.max_dia, silencio_desde = EXCLUDED.silencio_desde, silencio_hasta = EXCLUDED.silencio_hasta, zona = EXCLUDED.zona, actualizada = now()",
                    [sub, p["max_dia"], p["silencio_desde"], p["silencio_hasta"], p["zona"]])
    return {"prefs": p}


@router.post("/api/alertas", status_code=201)
def crear(request: Request, b: AlertaIn):
    """Crea una alerta. `params` según el tipo (ver `parametros` en GET /api/alertas)."""
    sub = current(request)["sub"]
    params = validar(b.tipo, b.params, sub)
    with db.pool().connection() as con:
        filas = con.execute("SELECT tipo FROM alertas WHERE sub = %s", [sub]).fetchall()
        if len(filas) >= MAX_ALERTAS:
            raise HTTPException(409, f"Máximo {MAX_ALERTAS} alertas; borra alguna antes")
        if b.tipo == "ruta" and sum(f["tipo"] == "ruta" for f in filas) >= MAX_RUTA:
            raise HTTPException(409, f"Máximo {MAX_RUTA} alertas de ruta (cada una consulta varios puntos)")
        a = con.execute("INSERT INTO alertas (sub, tipo, nombre, params) VALUES (%s,%s,%s,%s) RETURNING *",
                        [sub, b.tipo, (b.nombre or "").strip() or None, json.dumps(params)]).fetchone()
    return _vista(a)


@router.patch("/api/alertas/{aid}")
def cambiar(request: Request, aid: int, b: AlertaPatch):
    """Pausa o reanuda (`activa`) o renombra una alerta."""
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        a = con.execute("UPDATE alertas SET activa = coalesce(%s, activa), nombre = CASE WHEN %s THEN %s ELSE nombre END WHERE id = %s AND sub = %s RETURNING *",
                        [b.activa, b.nombre is not None, (b.nombre or "").strip() or None, aid, sub]).fetchone()
    if not a:
        raise HTTPException(404, "No existe esa alerta")
    return _vista(a)


@router.delete("/api/alertas/{aid}")
def borrar(request: Request, aid: int):
    sub = current(request)["sub"]
    with db.pool().connection() as con:
        if not con.execute("DELETE FROM alertas WHERE id = %s AND sub = %s", [aid, sub]).rowcount:
            raise HTTPException(404, "No existe esa alerta")
    return {"ok": True}


_comprobaciones: dict[str, list[float]] = {}


@router.get("/api/alertas/{aid}/comprobar")
async def comprobar(request: Request, aid: int):
    """Evalúa ahora una alerta SIN mandar nada: si saltaría, con qué texto y si lo frenaría el silencio o el tope. Como mucho 20 al hora por persona."""
    sub = current(request)["sub"]
    q = [t for t in _comprobaciones.get(sub, []) if time.time() - t < 3600]
    if len(q) >= 20:
        raise HTTPException(429, "Demasiadas comprobaciones; inténtalo más tarde")
    _comprobaciones[sub] = [*q, time.time()]
    with db.pool().connection() as con:
        a = con.execute("SELECT * FROM alertas WHERE id = %s AND sub = %s", [aid, sub]).fetchone()
    if not a:
        raise HTTPException(404, "No existe esa alerta")
    f: Fuentes | None = getattr(request.app.state, "fuentes_alertas", None)
    if f is None:
        raise HTTPException(503, "Las alertas no están activas en este servidor")
    p, ahora = prefs_de(sub), datetime.now(timezone.utc)
    try:
        ds = await evaluar(a, _Memo(f), p, ahora, sub)
    except RuntimeError as e:
        return {"saltaria": False, "error": str(e)}
    hoy = enviadas_hoy(sub, p, ahora)
    return {"saltaria": bool(ds), "avisos": [{"titulo": d["titulo"], "cuerpo": d["cuerpo"], "cuando": d["cuando"].isoformat(), "en_silencio": en_silencio(p, d["cuando"])} for d in ds],
            "enviadas_hoy": hoy, "tope": p["max_dia"], "tope_alcanzado": hoy >= p["max_dia"]}


def borrar_de(sub: str) -> None:
    with db.pool().connection() as con:
        con.execute("DELETE FROM alertas WHERE sub = %s", [sub])
        con.execute("DELETE FROM alertas_prefs WHERE sub = %s", [sub])
        con.execute("DELETE FROM alertas_envios WHERE sub = %s", [sub])


def exportar_de(sub: str) -> dict[str, Any]:
    return {**de_persona(sub), "prefs": prefs_de(sub)}

