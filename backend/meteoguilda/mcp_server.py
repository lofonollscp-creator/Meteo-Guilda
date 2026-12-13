"""Servidor MCP de Meteo Guilda: expone los datos a modelos de IA (Claude, GPT, etc.).

Es un cliente fino de la API REST (mismas cachés y límites). Transportes:
  python -m meteoguilda.mcp_server            -> stdio (Claude Desktop / Claude Code local)
  python -m meteoguilda.mcp_server --http     -> HTTP streamable en :8001/mcp (token con MG_MCP_TOKEN)
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import sys
import time
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

API = os.environ.get("MG_API", "http://127.0.0.1:8000")


class ErrorLegible(ToolError, RuntimeError):
    """Error que el modelo SÍ ve con su texto (el SDK 2 oculta el de las excepciones genéricas tras «Error executing tool …»)."""

mcp = MCPServer(
    "Meteo Guilda / Radio Guilda",
    instructions=(
        "Datos meteorológicos SIN cocinar: media de modelos numéricos abiertos (ECMWF IFS y AIFS, ICON, GFS, Météo-France, GEM, UK Met Office, KNMI; 'por_modelo' trae cada uno para contrastar) y "
        "observaciones reales (balizas APRS con control de calidad, METAR y estaciones XEMA de Cataluña). Usa get_forecast_data para razonar tú mismo con los datos; "
        "get_ai_forecast devuelve además un resumen automático por reglas. Cita siempre la confianza, no inventes "
        "cifras y recuerda consultar los avisos oficiales (AEMET, Meteocat, Météo-France) en actividades de riesgo. "
        "Los niveles de riesgo de plan_route son 0 favorable, 1 precaución, 2 desaconsejable. Radio Guilda añade repetidores "
        "(BrandMeister y listados abiertos), propagación, satélites, ventanas para operar en portátil y un cuaderno de contactos "
        "(QSO/QSL) que requiere la clave del cuaderno (parámetro key o variable MG_LOGBOOK_KEY). Además: get_air_quality (aire, UV, polen), plan_activity "
        "(mejores ventanas para senderismo, ciclismo, dron, colada, estrellas o playa), my_activities / best_windows (actividades con los límites de la persona) y, con el inicio de sesión (OAuth), herramientas de la cuenta de la persona: "
        "get_my_location / get_forecast_here («mi ubicación»), ajustes de IA y ask_assistant (consume tokens de su proveedor)."),
)
_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=API, timeout=60, headers={"User-Agent": "MeteoGuilda-MCP/0.2"})
    return _client


def _auth(key: str | None) -> dict:
    k = key or os.environ.get("MG_LOGBOOK_KEY")
    if not k:
        raise ErrorLegible("Falta la clave del cuaderno: pásala en `key` o define MG_LOGBOOK_KEY")
    return {"Authorization": f"Bearer {k}"}


def _who(ctx: Context | None) -> dict | None:
    """Persona que se autenticó con OAuth en esta petición (la pone el middleware en cabeceras internas); None con la clave fija."""
    try:
        h = ctx.request_context.request.headers
    except Exception:  # noqa: BLE001
        return None
    sub = h.get("x-mg-sub")
    return {"sub": sub, "email": h.get("x-mg-email", "")} if sub else None


def _need_who(ctx: Context | None) -> dict:
    w = _who(ctx)
    if not w:
        raise ErrorLegible("Esta herramienta es de tu cuenta: conéctate con el inicio de sesión de Guilda Work (OAuth). La clave fija del MCP no identifica a nadie.")
    return w


async def _as(who: dict, method: str, path: str, **kw) -> Any:
    """Llamada a la API en nombre de la persona (usa su proveedor de IA, sus ajustes y su ubicación)."""
    kw["headers"] = {**kw.get("headers", {}), "X-Admin-Token": os.environ.get("MG_ADMIN_TOKEN", ""), "X-Act-As": who["sub"], "X-Act-Email": who.get("email", "")}
    return await _call(method, path, **kw)


async def _call(method: str, path: str, **kw) -> Any:
    if kw.get("params"):
        kw["params"] = {k: v for k, v in kw["params"].items() if v is not None}
    r = await client().request(method, path, **kw)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail", r.text)
        except ValueError:
            detail = r.text
        raise ErrorLegible(f"API {r.status_code}: {detail}")
    if r.status_code == 204 or not r.content:
        return {}
    if r.headers.get("content-type", "").startswith("application/json"):
        return r.json()
    return {"texto": r.text}


# ---------- respuestas grandes por enlace (ver descargas.py) ----------
UMBRAL_ENLACE = 60_000          # bytes de JSON: por encima, la respuesta va en un fichero por enlace y el modelo recibe un resumen


async def _enlace(ctx: Context | None, nombre: str, tipo: str, contenido: str) -> dict:
    """Guarda el contenido en la API y devuelve el enlace firmado (caduca en una hora)."""
    w = _who(ctx) if ctx is not None else None
    return await _call("POST", "/api/descargas", headers={"X-Admin-Token": os.environ.get("MG_ADMIN_TOKEN", "")},
                       json={"nombre": nombre, "tipo": tipo, "contenido": contenido, "sub": (w or {}).get("sub")})


def _resumen(datos: Any) -> dict:
    if isinstance(datos, list):
        return {"elementos": len(datos), "primeros": datos[:5]}
    if isinstance(datos, dict):
        return {k: (f"{len(v)} elementos (en el fichero)" if isinstance(v, (list, dict)) and len(json.dumps(v, default=str)) > 2000 else v) for k, v in datos.items()}
    return {}


async def _quiza_enlace(ctx: Context | None, nombre: str, datos: Any) -> Any:
    """Si la respuesta es grande, la deja en un fichero JSON por enlace y devuelve un resumen; si no, la devuelve tal cual."""
    texto = json.dumps(datos, ensure_ascii=False, default=str)
    if len(texto.encode()) <= UMBRAL_ENLACE:
        return datos
    return {"respuesta_grande": True, "descarga": await _enlace(ctx, f"{nombre}.json", "application/json", texto), "resumen": _resumen(datos),
            "nota": "La respuesta completa es grande: está en el fichero del enlace (JSON). Aquí va un resumen; acota la consulta para recibirla entera."}


@mcp.tool()
async def list_places() -> list[dict]:
    """Los 6 lugares principales (Garòs, Premià de Mar, Tórtoles de Esgueva, Bresca, La Garrovilla,
    Bagnères-de-Bigorre) con una instantánea: temperatura, racha máxima y lluvia en 24 h."""
    return await _call("GET", "/api/places")


@mcp.tool()
async def search_place(query: str) -> list[dict]:
    """Busca cualquier lugar por nombre y devuelve coordenadas y altitud (para usarlas en otras herramientas)."""
    return await _call("GET", "/api/search", params={"q": query})


@mcp.tool()
async def get_forecast_data(lat: float, lon: float, ctx: Context = None) -> dict:
    """Datos previstos crudos en tramos de 3 h hasta 5 días: temperatura, lluvia, nieve, viento y rachas (km/h),
    dirección, nubes, humedad, presión, CAPE, isocero, con rango entre modelos y confianza, más balizas APRS
    cercanas. Sin texto de IA: interprétalos tú. Si la respuesta es muy grande, llega como enlace de descarga (JSON) con un resumen."""
    return await _quiza_enlace(ctx, "prevision", await _call("GET", "/api/raw", params={"lat": lat, "lon": lon}))


@mcp.tool()
async def get_probabilities(place: str | None = None, lat: float | None = None, lon: float | None = None) -> dict:
    """Previsión probabilista con los conjuntos de ECMWF, DWD ICON y NOAA GEFS (122 escenarios, 5 días): por tramos de 3 h, percentiles
    10/50/90 de temperatura y racha y probabilidad de lluvia (≥ 0,2 y ≥ 2 mm) y de rachas (≥ 50 y ≥ 70 km/h); por día, probabilidad de
    ≥ 1 y ≥ 10 mm y máxima/mínima en percentiles. Pasa `place` (slug de un lugar principal) o lat+lon. En otros puntos puede no estar
    disponible si la cuota de Open-Meteo va justa."""
    return await _call("GET", "/api/ensemble", params={"place": place} if place else {"lat": lat, "lon": lon})


@mcp.tool()
async def get_next_hours(place: str | None = None, lat: float | None = None, lon: float | None = None) -> dict:
    """Tiempo actual y lluvia cada 15 minutos en las próximas 3 h (modelos de alta resolución ICON-D2/AROME), con una frase por reglas
    y la lluvia medida en la última hora por las estaciones oficiales cercanas. Para «¿me mojo si salgo ya?» y «¿qué temperatura hace?»:
    `actual.temp_c` y `actual.humedad_pct` van ajustadas a lo que miden las estaciones oficiales cercanas de altitud parecida
    (`actual.fuente` = estaciones | modelo; `actual.temp_modelo_c` es la del modelo sin ajustar y `actual.nota` lo explica)."""
    return await _call("GET", "/api/ahora", params={"place": place} if place else {"lat": lat, "lon": lon})


@mcp.tool()
async def get_forecast_by_name(place_name: str) -> dict:
    """Busca un pueblo o ciudad por su nombre («Sitges», «Vielha», «Santa Cruz, Tenerife») y devuelve directamente sus datos previstos
    (como get_forecast_data) junto al lugar elegido y las demás coincidencias, por si hay homónimos. Evita encadenar search_place y get_forecast_data."""
    hits = await _call("GET", "/api/search", params={"q": place_name})
    if not hits:
        raise ErrorLegible(f"No he encontrado ningún lugar llamado «{place_name}»")
    h = hits[0]
    return {"lugar": h, "otras_coincidencias": hits[1:4], "datos": await _call("GET", "/api/raw", params={"lat": h["lat"], "lon": h["lon"]})}


@mcp.tool()
async def get_ai_forecast(place: str | None = None, lat: float | None = None, lon: float | None = None, refresh: bool = False) -> dict:
    """Resumen automático por reglas (resumen, riesgos, recomendaciones) más los datos de origen de todos los modelos y
    observaciones. La lectura redactada por IA la pide la web con los ajustes de cada persona; aquí razona tú con los datos. Pasa `place` (slug: garos, premia-de-mar, tortoles-de-esgueva, bresca, la-garrovilla,
    bagneres-de-bigorre) o lat+lon."""
    params = {"place": place} if place else {"lat": lat, "lon": lon}
    if refresh:                       # vuelve a consultar los modelos (como mucho una vez cada 5 min por lugar)
        params["refresh"] = 1
    return await _call("GET", "/api/forecast", params=params)


@mcp.tool()
async def get_nearby_observations(lat: float, lon: float, radius_km: float = 40) -> list[dict]:
    """Observaciones reales recientes cercanas: balizas APRS/CWOP (con control de calidad), METAR de aeropuertos y estaciones XEMA (Cataluña). Campo `fuente`."""
    return await _call("GET", "/api/observations", params={"lat": lat, "lon": lon, "km": radius_km})


@mcp.tool()
async def plan_route(waypoints: list[dict] | None = None, mode: Literal["foot", "car"] = "foot", depart_iso: str | None = None,
                     with_ai_reading: bool = False, route_id: int | None = None, ctx: Context = None) -> dict:
    """Planifica una ruta a pie o en coche y evalúa la meteo a la hora de paso en cada punto.
    `waypoints`: lista de {"lat":…, "lon":…} (mínimo 2), o `route_id` = una de tus rutas guardadas (list_saved_routes; si vino de un GPX
    se usa su traza real; requiere OAuth). `depart_iso`: salida en ISO 8601 con zona (máx. 72 h).
    Devuelve distancia, duración, desnivel, nivel de riesgo (0-2) por tramo con motivos, mejores ventanas
    de salida, balizas y repetidores cercanos al recorrido."""
    body = {"waypoints": waypoints or [], "mode": mode, "depart": depart_iso, "ia": with_ai_reading, "ruta_id": route_id}
    res = await (_as(_need_who(ctx), "POST", "/api/route", json=body) if route_id is not None else _call("POST", "/api/route", json=body))
    res.pop("geometria", None)  # pesada; el modelo no la necesita
    return await _quiza_enlace(ctx, "ruta", res)


@mcp.tool()
async def get_vhf_propagation(lat: float, lon: float) -> dict:
    """Propagación troposférica VHF/UHF prevista (gradiente de refractividad: normal, super-refracción, conducto)
    en las próximas 72 h, y locator Maidenhead del punto. Indicador orientativo."""
    return await _call("GET", "/api/propagation", params={"lat": lat, "lon": lon})


@mcp.tool()
async def mountain_report(lat: float, lon: float, altitude: float | None = None) -> dict:
    """Parte de montaña EN LA CUMBRE (a `altitude` m; sin ella, la del terreno en el punto): 72 h de temperatura, sensación térmica, isoterma de 0 °C,
    cota de nieve, nieve nueva y en el suelo, viento y rachas en cresta, nivel por hora (0 bien, 1 precaución, 2 desaconsejado) y sus motivos,
    resumen por día, mejores franjas de día y peligro de aludes (boletín de AEMET en el Pirineo). Orientativo."""
    p: dict = {"lat": lat, "lon": lon}
    if altitude is not None:
        p["altitud"] = altitude
    r = await _call("GET", "/api/montana", params=p)
    r["horas"] = r.get("horas", [])[:24]          # el resumen por día cubre las 72 h
    return r


@mcp.tool()
async def avalanche_bulletin(lat: float, lon: float) -> dict:
    """Boletín de peligro de aludes para un punto: zona (Pirineo catalán o navarro-aragonés), nivel europeo 1-5 leído del boletín de AEMET,
    texto y enlaces a los boletines oficiales. Fuera del Pirineo, solo los enlaces."""
    return await _call("GET", "/api/montana/aludes", params={"lat": lat, "lon": lon})


@mcp.tool()
async def energy_best_hours(lat: float, lon: float, kwp: float = 0, tilt: float = 30, orientation: float = 180, load_kwh: float = 2, hours: int = 2) -> dict:
    """Mejores horas para gastar `load_kwh` kWh en `hours` horas seguidas (lavadora, coche, bomba de calor) en las próximas 36 h: coste con el precio
    horario de la luz (PVPC, solo España) y % que cubren las placas solares (kwp; tilt = inclinación; orientation en grados de brújula, 180 = sur).
    Con kwp = 0, solo el precio. Producción orientativa a partir de la irradiancia prevista."""
    return await _call("GET", "/api/energia", params={"lat": lat, "lon": lon, "kwp": kwp, "inclinacion": tilt, "orientacion": orientation,
                                                       "consumo_kwh": load_kwh, "duracion_h": hours})


@mcp.tool()
async def electricity_prices() -> dict:
    """Precio horario de la luz en España (PVPC, €/kWh) de hoy y, desde las ~20:30, de mañana."""
    return await _call("GET", "/api/energia/precios")


@mcp.tool()
async def my_solar_setup(ctx: Context, lat: float | None = None, lon: float | None = None, load_kwh: float | None = None, hours: int | None = None) -> dict:
    """Mejores horas con las placas y el consumo típico que la persona tiene guardados (y su lugar si no das lat/lon). Requiere OAuth."""
    p = {k: v for k, v in {"lat": lat, "lon": lon, "consumo_kwh": load_kwh, "duracion_h": hours}.items() if v is not None}
    return await _as(_need_who(ctx), "GET", "/api/energia/mia", params=p)


@mcp.tool()
async def save_solar_setup(ctx: Context, kwp: float, tilt: float = 30, orientation: float = 180, load_kwh: float = 2, hours: int = 2,
                           lat: float | None = None, lon: float | None = None, name: str | None = None) -> dict:
    """Guarda las placas de la persona (kWp, inclinación, orientación en grados de brújula, 180 = sur), su consumo típico y el lugar. Requiere OAuth."""
    return await _as(_need_who(ctx), "PUT", "/api/energia/instalacion", json={"kwp": kwp, "inclinacion": tilt, "orientacion": orientation, "consumo_kwh": load_kwh,
                                                                            "duracion_h": hours, "lat": lat, "lon": lon, "nombre": name})


@mcp.tool()
async def electricity_price_history(days: int = 7) -> dict:
    """Histórico del precio de la luz (PVPC, España): los últimos `days` días (1-30) y hoy y mañana hora a hora (mapa de calor día × hora),
    media, mínimo y máximo de cada día, media de cada hora, las horas que suelen ser más baratas y caras, y hoy/mañana frente a la media."""
    return await _call("GET", "/api/energia/historico", params={"dias": days})


@mcp.tool()
async def electricity_prices_next_hours() -> dict:
    """Precio de la luz (PVPC, España) desde la hora en curso: cada hora con nivel (barata/media/cara) y periodo 2.0TD, el de ahora,
    mínimo, máximo, media, tramos del mismo nivel y los bloques más baratos de 1, 2, 3 y 4 h. Es la parte `proximas` de electricity_prices."""
    r = await _call("GET", "/api/energia/precios")
    return {**(r.get("proximas") or {}), "tarifa": r.get("tarifa"), "nota": r.get("nota")} if isinstance(r, dict) else r


@mcp.tool()
async def appliance_catalog() -> dict:
    """Catálogo de aparatos de casa con potencia y uso típicos (nevera, lavadora, termo, coche eléctrico, emisora de HF…) para electricity_consumption."""
    return await _call("GET", "/api/energia/aparatos")


@mcp.tool()
async def electricity_consumption(appliances: list[dict], lat: float | None = None, lon: float | None = None, fixed_price: float | None = None) -> dict:
    """Cuánto gastan y cuestan los aparatos enchufados: kWh/día y /mes, €/mes con el PVPC de las próximas 24 h (o `fixed_price` €/kWh),
    desglose y cuándo poner lo que se puede mover de hora (y lo que ahorrarías). Cada aparato: {nombre o id del catálogo, cantidad?, potencia_w?,
    horas_dia?, usos_semana?, kwh_uso?, kwh_dia?, standby_w?, desplazable?, duracion_h?}; los del catálogo se completan con valores típicos."""
    body = {"aparatos": appliances, "lat": lat, "lon": lon, "precio_fijo": fixed_price}
    return await _call("POST", "/api/energia/consumo", json={k: v for k, v in body.items() if v is not None})


@mcp.tool()
async def my_appliances(ctx: Context, fixed_price: float | None = None) -> dict:
    """Consumo y coste de los aparatos que la persona tiene guardados en su cuenta (lista y cálculo). Requiere OAuth."""
    who = _need_who(ctx)
    lista = await _as(who, "GET", "/api/energia/aparatos/mios")
    if not (lista or {}).get("aparatos"):
        return {"aparatos": [], "nota": "No tiene aparatos guardados: usa save_my_appliances"}
    return await _as(who, "GET", "/api/energia/consumo/mio", params={"precio_fijo": fixed_price} if fixed_price else None)


@mcp.tool()
async def save_my_appliances(ctx: Context, appliances: list[dict]) -> dict:
    """Guarda (sustituye) la lista de aparatos de la persona, con el formato de electricity_consumption (máx. 60). Requiere OAuth."""
    return await _as(_need_who(ctx), "PUT", "/api/energia/aparatos/mios", json={"aparatos": appliances})


@mcp.tool()
async def sporadic_e(lat: float, lon: float, band: Literal["6m", "4m", "2m"] = "6m") -> dict:
    """Esporádica E AHORA con spots reales de PSKReporter (últimos 15 min, caché compartida de 5 min): estado para ese QTH (cerrada, en la zona,
    abierta), nubes (puntos medios de los saltos, con locator, distancia y rumbo desde el QTH, y hasta dónde se llegaría), recepciones cerca,
    foEs y MUF estimadas para 2000 km y si el 2 m puede abrirse. Orientativo: solo se ve lo que alguien escucha en digital (FT8)."""
    return await _call("GET", "/api/radio/es", params={"lat": lat, "lon": lon, "banda": band})


@mcp.tool()
async def tropo_directions(lat: float, lon: float) -> dict:
    """Tropo por direcciones: gradiente de refractividad (normal, super-refracción, conducto) en el punto y a 150 km en 8 rumbos para 24 h,
    con el mejor rumbo y su hora. Indicador orientativo de los modelos."""
    return await _call("GET", "/api/radio/tropo", params={"lat": lat, "lon": lon})


@mcp.tool()
async def vhf_now(lat: float, lon: float) -> dict:
    """Resumen VHF de un vistazo: esporádica E en 6 m (y si el 2 m puede abrirse) y tropo por direcciones, con una frase."""
    return await _call("GET", "/api/radio/vhf", params={"lat": lat, "lon": lon})


@mcp.tool()
async def get_hf_conditions() -> dict:
    """Condiciones solar-geomagnéticas actuales para HF: índice Kp, flujo solar (SFI) y lectura simplificada."""
    return await _call("GET", "/api/solar")


@mcp.tool()
async def find_repeaters(lat: float, lon: float, radius_km: float = 60) -> list[dict]:
    """Repetidores de radioaficionado cercanos: frecuencia, desplazamiento, subtono CTCSS, modo, distancia y si
    el punto está dentro de su cobertura estimada por línea de vista."""
    return await _call("GET", "/api/repeaters/near", params={"lat": lat, "lon": lon, "km": radius_km})


@mcp.tool()
async def repeater_coverage_at(lat: float, lon: float, mode: Literal["DMR", "FM", "D-STAR", "C4FM", "todos"] = "DMR", band: str | None = None) -> dict:
    """Qué repetidores llegan a este punto según su cobertura estimada por línea de vista sobre el relieve (DMR por defecto)."""
    return await _call("GET", "/api/radio/cobertura/punto", params={"lat": lat, "lon": lon, "modo": mode, "banda": band})


@mcp.tool()
async def repeater_coverage_map(south: float, west: float, north: float, east: float, mode: Literal["DMR", "FM", "D-STAR", "C4FM", "todos"] = "DMR",
                                band: str | None = None) -> dict:
    """Mapa de coberturas de repetidores en una zona (máx. 6°): cada repetidor con su polígono [[lat, lon], …] de cobertura estimada.
    Los que faltan se calculan en segundo plano."""
    return await _call("GET", "/api/radio/cobertura", params={"bbox": f"{south},{west},{north},{east}", "modo": mode, "banda": band})


@mcp.tool()
async def radio_memories(lat: float, lon: float, km: float = 30, mode: Literal["FM", "DMR", "D-STAR", "C4FM", "todos"] = "FM",
                         band: str | None = None, format: Literal["json", "chirp", "csv"] = "json") -> dict:
    """Memorias para la emisora con los repetidores a menos de `km`: JSON, CSV de CHIRP (solo FM analógico) o CSV general (todos los modos).
    En CSV devuelve {"texto": …} listo para guardar como fichero."""
    return await _call("GET", "/api/radio/memorias", params={"lat": lat, "lon": lon, "km": km, "modo": mode, "banda": band, "formato": format})


@mcp.tool()
async def radio_along_route(coords: list[list[float]], mode: Literal["FM", "DMR", "D-STAR", "C4FM", "todos"] = "FM", step_km: float = 5) -> dict:
    """Radio por el camino: a lo largo de la ruta (coords [[lat, lon], …]) qué repetidores llegan cada `step_km`, cuántas emisoras FM se oyen,
    % del recorrido con repetidor, huecos sin cobertura y los repetidores que más camino cubren."""
    return await _call("POST", "/api/radio/ruta", json={"coords": coords, "modo": mode, "paso_km": step_km})


@mcp.tool()
async def radio_route_memories(coords: list[list[float]], mode: Literal["FM", "DMR", "D-STAR", "C4FM", "todos"] = "FM",
                               format: Literal["json", "chirp", "csv"] = "chirp") -> dict:
    """Memorias para la emisora con los repetidores que cubren la ruta (coords [[lat, lon], …]), en el orden del camino."""
    return await _call("POST", "/api/radio/memorias/ruta", json={"coords": coords, "modo": mode, "formato": format})


@mcp.tool()
async def radio_favorites(ctx: Context) -> dict:
    """Tus repetidores y centros emisores favoritos (con el estado en BrandMeister de los DMR). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/radio/favoritos")


@mcp.tool()
async def add_radio_favorite(ctx: Context, kind: Literal["repetidor", "emisora", "radio"], ref: str, name: str | None = None) -> dict:
    """Guarda un favorito de radio: kind=repetidor con ref = id del repetidor, kind=emisora con ref = id del centro emisor, o
    kind=radio con ref = nombre de la radio (RAC1, France Inter…). Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/radio/favoritos", json={"tipo": kind, "ref": ref, "nombre": name})


@mcp.tool()
async def find_radio_station(name: str, lat: float | None = None, lon: float | None = None, max_km: float = 150) -> dict:
    """Busca una radio por su nombre (RAC1, Catalunya Ràdio, France Inter, Canal Sur…) en España y Francia: frecuencias FM (centro,
    potencia, RDS) y bloques DAB+ con su múltiplex; con lat/lon, de la más cercana a la más lejana y si llega ahí: estado llega/no_llega (cobertura calculada) o probable/improbable (aún sin
    calcular: estimación por distancia y potencia)."""
    return await _call("GET", "/api/radiodifusion/buscar", params={"q": name, "lat": lat, "lon": lon, "km": max_km})


@mcp.tool()
async def radio_station_along_route(coords: list[list[float]], station: str | None = None, step_km: float = 5, compact: bool = False) -> dict:
    """Sintoniza por el camino: coords [[lat, lon], …] de la ruta. Con station, en qué frecuencia FM oírla en cada tramo y dónde cambiar
    (cambios: desde_km, hasta_km, mhz, centro); sin station, qué radios se oyen en más parte del recorrido. compact=True (con station)
    devuelve puntos [lat, lon, MHz|null] para guiar sin conexión (modo coche de la app)."""
    return await _call("POST", "/api/radiodifusion/ruta", json={"coords": coords, "radio": station, "paso_km": step_km, "compacto": compact})


@mcp.tool()
async def propose_repeater(ctx: Context, action: Literal["nuevo", "corregir", "baja"], repeater_id: int | None = None,
                           callsign: str | None = None, freq_mhz: float | None = None, shift_khz: int | None = None,
                           tone_hz: float | None = None, mode: Literal["FM", "DMR", "D-STAR", "C4FM"] | None = None,
                           color_code: int | None = None, lat: float | None = None, lon: float | None = None,
                           locator: str | None = None, city: str | None = None, comment: str | None = None) -> dict:
    """Propón un repetidor nuevo (callsign, freq_mhz y lat/lon o locator), una corrección (repeater_id y los datos que cambian) o
    una baja (repeater_id). Queda pendiente hasta que la administración la revisa. Requiere OAuth."""
    datos = {k: v for k, v in {"callsign": callsign, "freq_mhz": freq_mhz, "shift_khz": shift_khz, "tone_hz": tone_hz, "mode": mode,
                                "color_code": color_code, "lat": lat, "lon": lon, "locator": locator, "city": city}.items() if v is not None}
    return await _as(_need_who(ctx), "POST", "/api/repetidores/propuestas",
                     json={"accion": action, "repetidor": repeater_id, "datos": datos, "comentario": comment})


@mcp.tool()
async def my_repeater_proposals(ctx: Context, since: str | None = None) -> dict:
    """Tus propuestas de repetidores y su estado (pendiente, aprobada, rechazada). Con since (ISO 8601), solo las revisadas después.
    `revisor` indica si tu cuenta puede revisar las de los demás. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/repetidores/propuestas/mias", params={"desde": since} if since else None)


@mcp.tool()
async def review_repeater_proposals(ctx: Context) -> dict:
    """Propuestas de repetidores pendientes de revisar. Solo cuentas de revisión (MG_ADMIN_SUBS). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/repetidores/propuestas/revision")


@mcp.tool()
async def resolve_repeater_proposal(ctx: Context, proposal_id: int, approve: bool, note: str | None = None) -> dict:
    """Aprueba (publica el repetidor con source «Comunidad» y avisa por push a quien lo propuso) o rechaza una propuesta.
    Solo cuentas de revisión. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", f"/api/repetidores/propuestas/revision/{proposal_id}", json={"aprobar": approve, "nota": note})


@mcp.tool()
async def propose_radio_station_name(ctx: Context, mhz: float, name: str, site_id: str | None = None, lat: float | None = None,
                                     lon: float | None = None, comment: str | None = None) -> dict:
    """Propón qué radio es una FM que los datos oficiales no nombran (las FM locales españolas: «el 87.7 es RAC1»): el centro
    (site_id, de broadcast_radio_at / broadcast_radio_map) o un punto (lat, lon: el centro más cercano en esa frecuencia). Se publica
    cuando lo aprueba una cuenta de revisión; entonces la radio se encuentra por su nombre. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/radiodifusion/nombres",
                     json={"mhz": mhz, "nombre": name, "sitio": site_id, "lat": lat, "lon": lon, "comentario": comment})


@mcp.tool()
async def my_radio_name_proposals(ctx: Context, since: str | None = None) -> dict:
    """Tus propuestas de nombres de emisora y su estado; con since (ISO 8601), solo las revisadas después. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/radiodifusion/nombres/mias", params={"desde": since} if since else None)


@mcp.tool()
async def review_radio_name_proposals(ctx: Context) -> dict:
    """Nombres de emisora propuestos pendientes de revisar, con el nombre que tienen ahora. Solo cuentas de revisión. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/radiodifusion/nombres/revision")


@mcp.tool()
async def resolve_radio_name_proposal(ctx: Context, proposal_id: int, approve: bool, note: str | None = None) -> dict:
    """Aprueba (la emisora toma ese nombre y se avisa por push a quien lo propuso) o rechaza un nombre de emisora propuesto.
    Solo cuentas de revisión. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", f"/api/radiodifusion/nombres/revision/{proposal_id}", json={"aprobar": approve, "nota": note})


@mcp.tool()
async def radio_favorite_changes(ctx: Context, days: int = 90, since: str | None = None) -> dict:
    """Cambios recientes que afectan a tus radios y centros emisores FAVORITOS: emisores nuevos o dados de baja (Arcom, Francia) y nombres
    de emisora aprobados por la comunidad. `since` (ISO) para ver solo lo posterior. También llegan por push al detectarse. Requiere OAuth."""
    p = {"dias": max(1, min(400, days))} | ({"desde": since} if since else {})
    return await _as(_need_who(ctx), "GET", "/api/radio/favoritos/cambios", params=p)


@mcp.tool()
async def broadcast_data_updates() -> dict:
    """De cuándo son los datos de radio FM/DAB+ (España y Francia), cuándo se comprobaron las fuentes oficiales (Arcom cada mes,
    listados del MTDFP), qué cambió (emisores nuevos y bajas en Francia, ya aplicados) y cuándo toca la próxima comprobación."""
    return await _call("GET", "/api/radiodifusion/actualizacion")


@mcp.tool()
async def fm_radio_memories(lat: float, lon: float, stations: list[str] | None = None, favorites: bool = False,
                            max_km: float = 80, format: Literal["json", "chirp"] = "json", ctx: Context = None) -> dict | str:
    """Radios FM para programar en la emisora o el receptor (canales WFM de solo recepción): de las emisoras dadas (stations), de tus
    radios favoritas (favorites=True, requiere OAuth) o, sin nada, las que se oyen en lat/lon. format=chirp devuelve el CSV de CHIRP."""
    prm = {"lat": lat, "lon": lon, "km": max_km, "formato": format}
    if stations:
        prm["radios"] = ",".join(stations)[:600]
    if favorites:
        prm["favoritas"] = "true"
        return await _as(_need_who(ctx), "GET", "/api/radiodifusion/memorias", params=prm)
    return await _call("GET", "/api/radiodifusion/memorias", params=prm)


@mcp.tool()
async def outing_live(lat: float, lon: float, until: str | None = None) -> dict:
    """Salida en directo (lo que muestra la Live Activity de la app): lluvia de la próxima hora cada 15 min, viento y rachas ahora,
    minutos de luz que quedan, avisos oficiales en el punto y una frase corta con el nivel (ok|atencion|peligro).
    until: hora prevista de llegada (ISO) para saber si llegarás con luz."""
    return await _call("GET", "/api/salida/directo", params={"lat": lat, "lon": lon, "hasta": until})


@mcp.tool()
async def service_status() -> dict:
    """Estado de Radio Guilda en lenguaje llano: si las previsiones salen de datos guardados (cuota de Open-Meteo), coberturas de radio
    pendientes, repetidores, APRS y si AEMET limita las consultas (avisos y observaciones de AEMET salen entonces de lo guardado, con su
    edad en «aemet.avisos_guardados_hace_min»). Úsalo cuando algo parezca desactualizado."""
    return await _call("GET", "/api/estado-servicio")


@mcp.tool()
async def broadcast_radio_at(lat: float, lon: float, mhz: float | None = None) -> dict:
    """Radio FM en un punto (España y Francia): qué emisoras se oyen según la cobertura estimada de cada centro emisor, los centros
    cercanos y, con mhz, quién emite en esa frecuencia por la zona. España con frecuencia, red y potencia; Francia con radio, frecuencia y potencia (Arcom) y sitios sin frecuencias (ANFR).
    «probables»: frecuencias de centros cuya cobertura aún no está calculada pero que por distancia y potencia seguramente llegan."""
    return await _call("GET", "/api/radiodifusion/punto", params={"lat": lat, "lon": lon, "mhz": mhz})


@mcp.tool()
async def broadcast_radio_map(south: float, west: float, north: float, east: float, kind: Literal["fm", "dab", "todos"] = "fm") -> dict:
    """Mapa de centros emisores de radio FM o DAB+ en una zona (máx. 6°) con su cobertura estimada [[lat, lon], …]."""
    return await _call("GET", "/api/radiodifusion/mapa", params={"bbox": f"{south},{west},{north},{east}", "tipo": kind})


@mcp.tool()
async def dab_blocks(lat: float, lon: float) -> dict:
    """Radio digital DAB+ en un punto: bloques de las redes estatales españolas (FU-E y MF-I/MF-II de la provincia o isla, con MHz)
    o centros DAB+ cercanos en Francia."""
    return await _call("GET", "/api/radiodifusion/dab", params={"lat": lat, "lon": lon})


@mcp.tool()
async def brandmeister_status(repeater_id: int) -> dict:
    """Estado de un repetidor DMR (id de Radio Guilda) en BrandMeister: conectado o no, último contacto, máster y grupos de habla estáticos."""
    return await _call("GET", f"/api/repeaters/{repeater_id}/brandmeister")


@mcp.tool()
async def radio_link_profile(lat1: float, lon1: float, lat2: float, lon2: float, h1_m: float = 10, h2_m: float = 1.5, freq_mhz: float = 145,
                             power_w: float = 5, gain_tx_dbi: float = 2.15, gain_rx_dbi: float = 2.15, cable_loss_db: float = 0,
                             sensitivity_dbm: float = -118) -> dict:
    """Perfil de un enlace punto a punto (≤ 200 km): terreno con curvatura, línea de vista, 1.ª zona de Fresnel, obstáculo peor, pérdida en
    espacio libre y por difracción, potencia recibida y margen (bueno ≥ 10 dB, justo 0–10, no llega < 0)."""
    return await _call("GET", "/api/radio/enlace", params={"lat1": lat1, "lon1": lon1, "lat2": lat2, "lon2": lon2, "h1": h1_m, "h2": h2_m,
                                                           "freq_mhz": freq_mhz, "pot_w": power_w, "gan_tx_dbi": gain_tx_dbi,
                                                           "gan_rx_dbi": gain_rx_dbi, "cables_db": cable_loss_db, "sens_dbm": sensitivity_dbm})


@mcp.tool()
async def radio_calculator(kind: Literal["antena", "potencia", "cable", "roe", "horizonte", "espacio_libre"], freq_mhz: float | None = None,
                           w: float | None = None, dbm: float | None = None, ganancia_dbi: float | None = None, perdidas_db: float | None = None,
                           cable: str | None = None, metros: float | None = None, roe: float | None = None, w_directa: float | None = None,
                           w_reflejada: float | None = None, h1_m: float | None = None, h2_m: float | None = None, km: float | None = None,
                           factor_velocidad: float | None = None) -> dict:
    """Calculadoras de radio: antena (freq_mhz), potencia (w o dbm, ganancia_dbi, perdidas_db → PIRE/PRA), cable (cable, metros, freq_mhz, w),
    roe (roe o w_directa + w_reflejada), horizonte (h1_m, h2_m) y espacio_libre (km, freq_mhz)."""
    prm = {k: v for k, v in {"freq_mhz": freq_mhz, "w": w, "dbm": dbm, "ganancia_dbi": ganancia_dbi, "perdidas_db": perdidas_db, "cable": cable,
                              "metros": metros, "roe": roe, "w_directa": w_directa, "w_reflejada": w_reflejada, "h1_m": h1_m, "h2_m": h2_m,
                              "km": km, "factor_velocidad": factor_velocidad}.items() if v is not None}
    return await _call("GET", "/api/radio/calculadora", params={"tipo": kind, **prm})


@mcp.tool()
async def maidenhead(lat: float | None = None, lon: float | None = None, locator: str | None = None) -> dict:
    """Convierte coordenadas a locator Maidenhead (p. ej. JN58td) o un locator a coordenadas centrales."""
    return await _call("GET", "/api/locator", params={"lat": lat, "lon": lon, "loc": locator})


@mcp.tool()
async def search_repeaters(query: str | None = None, lat: float | None = None, lon: float | None = None, radius_km: float = 60,
                           mode: Literal["FM", "DMR", "D-STAR", "C4FM"] | None = None, band: str | None = None, limit: int = 40, ctx: Context = None) -> Any:
    """Busca repetidores: por texto (indicativo o ciudad) o por cercanía (lat+lon+radius_km). Filtra por modo (FM, DMR, D-STAR,
    C4FM) y banda (2m, 70cm...). Datos de BrandMeister y listados abiertos (HearHam); incluye color code, subtono y desplazamiento."""
    if lat is not None and lon is not None:
        return await _quiza_enlace(ctx, "repetidores", await _call("GET", "/api/repeaters/near", params={"lat": lat, "lon": lon, "km": radius_km, "mode": mode, "band": band, "limit": limit}))
    return await _quiza_enlace(ctx, "repetidores", await _call("GET", "/api/repeaters", params={"q": query, "mode": mode, "band": band, "limit": limit}))


@mcp.tool()
async def get_repeater(repeater_id: int, compute_coverage: bool = False, ctx: Context = None) -> dict:
    """Ficha completa de un repetidor. Con compute_coverage=True calcula y guarda su cobertura estimada por línea de vista
    (tarda unos segundos) y devuelve el polígono GeoJSON."""
    if compute_coverage:
        return await _quiza_enlace(ctx, f"repetidor-{repeater_id}", await _call("POST", f"/api/repeaters/{repeater_id}/coverage"))
    return await _quiza_enlace(ctx, f"repetidor-{repeater_id}", await _call("GET", f"/api/repeaters/{repeater_id}"))


@mcp.tool()
async def repeater_stats() -> dict:
    """Resumen del catálogo de repetidores: total, por modo y por banda, fuentes y fecha de actualización."""
    return await _call("GET", "/api/repeaters/stats")


@mcp.tool()
async def satellite_passes(lat: float, lon: float, hours: float = 24, min_elevation: float = 10, norad_ids: list[int] | None = None, ctx: Context = None) -> dict:
    """Próximos pasos de satélites de aficionados (ISS, SO-50, RS-44, AO-7...) sobre un punto: AOS/LOS (UTC), elevación máxima,
    azimuts y traza para dibujar el cielo. Sin norad_ids usa los más habituales."""
    params = {"lat": lat, "lon": lon, "hours": hours, "min_el": min_elevation}
    if norad_ids:
        params["sats"] = ",".join(map(str, norad_ids))
    return await _quiza_enlace(ctx, "pasos-satelites", await _call("GET", "/api/satellites/passes", params=params))


@mcp.tool()
async def sun_moon(lat: float, lon: float, when_iso: str | None = None) -> dict:
    """Orto, ocaso, crepúsculos y horas de luz del Sol, y fase e iluminación de la Luna (útil para HF, rutas y astrofotografía)."""
    return await _call("GET", "/api/astro", params={"lat": lat, "lon": lon, "when": when_iso})


@mcp.tool()
async def portable_operation_window(lat: float, lon: float) -> dict:
    """Mejores ventanas para operar al aire libre (SOTA/POTA/campo) en las próximas 48 h, con riesgo por rachas (mástil), lluvia,
    tormentas (desconectar antenas) y noche."""
    return await _call("GET", "/api/portable", params={"lat": lat, "lon": lon})


@mcp.tool()
async def get_official_warnings(lat: float, lon: float) -> dict:
    """Avisos oficiales vigentes (AEMET/Meteoalerta) que afectan a un punto, con nivel (amarillo/naranja/rojo), zona, horas e instrucciones, más enlaces
    oficiales (AEMET, Meteocat, Météo-France, MeteoAlarm). `disponible=false` significa que el servidor no puede consultarlos: no es «sin avisos»."""
    return await _call("GET", "/api/avisos", params={"lat": lat, "lon": lon})


@mcp.tool()
async def radio_operating_windows(lat: float, lon: float, mode: str = "fijo") -> dict:
    """Cuándo conviene operar en las próximas 48 h, en tramos de 3 h: HF (luz, línea gris, estado solar), tropo VHF/UHF, pasos de satélites y,
    con mode="portatil" (POTA/SOTA/móvil), el tiempo para la antena. Notas 0-100 por capa, mejores tramos y bandas recomendadas."""
    return await _call("GET", "/api/radio/ventanas", params={"lat": lat, "lon": lon, "modo": mode})


@mcp.tool()
async def get_stations(south: float, west: float, north: float, east: float, max_age_min: int = 120, ctx: Context = None) -> Any:
    """Estaciones meteo APRS en un recuadro (con calidad: ok/range/outlier). Si son muchas, llegan como enlace de descarga (JSON) con un resumen."""
    return await _quiza_enlace(ctx, "estaciones", await _call("GET", "/api/stations", params={"south": south, "west": west, "north": north, "east": east, "max_age_min": max_age_min}))


@mcp.tool()
async def logbook_create_profile() -> dict:
    """Crea un cuaderno de contactos anónimo y devuelve su clave secreta (guárdala; solo se muestra una vez)."""
    return await _call("POST", "/api/profile")


@mcp.tool()
async def logbook_list(key: str | None = None, query: str | None = None, band: str | None = None, mode: str | None = None,
                       status: Literal["pending", "confirmed"] | None = None, limit: int = 50, ctx: Context = None) -> Any:
    """Lista contactos del cuaderno (QSO), con filtros. `status`: pending = sin QSL recibida, confirmed = con QSL recibida.
    Si la lista es muy grande, llega como enlace de descarga (JSON) con los primeros contactos."""
    return await _quiza_enlace(ctx, "contactos", await _call("GET", "/api/qso", headers=_auth(key), params={"q": query, "band": band, "mode": mode, "status": status, "limit": limit}))


@mcp.tool()
async def logbook_add(call: str, qso_at_iso: str, band: str | None = None, mode: str | None = None, freq_mhz: float | None = None,
                      rst_sent: str | None = "59", rst_rcvd: str | None = "59", grid: str | None = None, name: str | None = None,
                      notes: str | None = None, qsl_sent: bool = False, qsl_rcvd: bool = False, key: str | None = None) -> dict:
    """Añade un contacto al cuaderno. Avisa si ya habías trabajado ese indicativo."""
    body = {"call": call, "qso_at": qso_at_iso, "band": band, "mode": mode, "freq_mhz": freq_mhz, "rst_sent": rst_sent, "rst_rcvd": rst_rcvd,
            "grid": grid, "name": name, "notes": notes, "qsl_sent": qsl_sent, "qsl_rcvd": qsl_rcvd}
    return await _call("POST", "/api/qso", headers=_auth(key), json=body)


@mcp.tool()
async def logbook_mark_qsl(qso_id: int, sent: bool | None = None, received: bool | None = None, key: str | None = None) -> dict:
    """Marca un contacto como QSL enviada y/o recibida (confirmada)."""
    body = {k: v for k, v in {"qsl_sent": sent, "qsl_rcvd": received}.items() if v is not None}
    return await _call("PATCH", f"/api/qso/{qso_id}", headers=_auth(key), json=body)


@mcp.tool()
async def logbook_stats(key: str | None = None) -> dict:
    """Estadísticas del cuaderno: total, confirmados, indicativos y cuadros distintos, por banda/modo/mes, contacto más lejano."""
    return await _call("GET", "/api/qso/stats", headers=_auth(key))


@mcp.tool()
async def logbook_export_adif(key: str | None = None, ctx: Context = None) -> dict:
    """Exporta el cuaderno en formato ADIF como ENLACE DE DESCARGA (caduca en una hora): no devuelve el contenido. Enséñale el enlace a la persona."""
    adif = (await _call("GET", "/api/qso/adif", headers=_auth(key)))["texto"]
    return {**await _enlace(ctx, "radioguilda.adi", "text/plain; charset=utf-8", adif), "contactos": adif.upper().count("<EOR>")}


@mcp.tool()
async def logbook_import_adif(adif_text: str, key: str | None = None) -> dict:
    """Importa contactos desde el texto de un fichero ADIF."""
    return await _call("POST", "/api/qso/import", headers={**_auth(key), "content-type": "text/plain"}, content=adif_text.encode())


# ---------- Aire, actividades, ubicación y cuenta ----------
@mcp.tool()
async def get_air_quality(lat: float, lon: float) -> dict:
    """Calidad del aire (índice europeo EAQI), índice UV y polen de un punto: valores actuales, máximo de UV de hoy con consejo y próximas 24 h."""
    return await _call("GET", "/api/air", params={"lat": lat, "lon": lon})


@mcp.tool()
async def compare_places(places: list[dict]) -> dict:
    """Compara 2-4 lugares con los mismos modelos: temperatura ahora, mínima/máxima, lluvia, racha y nubes de las próximas 48 h, y un veredicto.
    `places` es una lista de {lat, lon, name}."""
    pts = ";".join(f"{float(p['lat'])},{float(p['lon'])},{str(p.get('name', '')).replace(';', ' ').replace(',', ' ')}" for p in places[:4])
    return await _call("GET", "/api/compare", params={"pts": pts})


@mcp.tool()
async def sea_report(lat: float, lon: float, activity: Literal["baño", "kayak", "paddle", "vela", "surf", "pesca"] = "baño",
                     sea_bearing: float | None = None) -> dict:
    """Parte de mar y playa para una actividad en 48 h: por hora, nivel (0 bien, 1 precaución, 2 desaconsejado) y motivos (olas, viento, rachas,
    terral, tormenta, agua fría), bandera orientativa de baño, temperatura del agua, mareas (pleamar/bajamar) y mejores franjas de día.
    `sea_bearing`: grados hacia el mar abierto si los sabes (si no, se estiman para detectar el terral). Orientativo: manda la bandera del socorrista."""
    params: dict = {"lat": lat, "lon": lon, "actividad": activity}
    if sea_bearing is not None:
        params["orientacion_mar"] = sea_bearing
    return await _call("GET", "/api/mar/parte", params=params)


@mcp.tool()
async def sea_activities() -> dict:
    """Actividades del parte de mar (baño, kayak, paddle, vela, surf, pesca) y los umbrales que usa cada una."""
    return await _call("GET", "/api/mar/actividades")


@mcp.tool()
async def climate_anomaly(lat: float, lon: float) -> dict:
    """¿Es normal este tiempo? Frente a 1991-2020 (ERA5, celda de ~25 km): hoy y los 7 próximos días (anomalía de la máxima, categoría,
    récords del día y si se batirían), últimos 30 días y mes en curso (anomalía de temperatura, % de la lluvia normal), días seguidos sin llover
    y lluvia del año frente a lo normal. Si responde `pendiente`, se están calculando las normales de ese lugar: reintenta en unos minutos."""
    return await _call("GET", "/api/clima/anomalia", params={"lat": lat, "lon": lon})


@mcp.tool()
async def climate_day(lat: float, lon: float, date: str) -> dict:
    """Normales y récords 1991-2020 de un día del calendario (`date` AAAA-MM-DD o MM-DD) en un punto: máxima y mínima medias y su dispersión,
    probabilidad de lluvia y récords de máxima, mínima y lluvia con su año."""
    return await _call("GET", "/api/clima/dia", params={"lat": lat, "lon": lon, "fecha": date})


@mcp.tool()
async def get_sea_state(lat: float, lon: float) -> dict:
    """Estado del mar de un punto costero: altura y periodo del oleaje, mar de fondo, dirección, temperatura del agua y estado Douglas, ahora y 48 h.
    `hay_mar=false` si el punto está tierra adentro."""
    return await _call("GET", "/api/mar", params={"lat": lat, "lon": lon})


@mcp.tool()
async def list_activities() -> list[dict]:
    """Actividades que sabe planificar `plan_activity` (senderismo, ciclismo, dron, colada, estrellas, playa)."""
    return await _call("GET", "/api/activities")


@mcp.tool()
async def plan_activity(activity: str, lat: float, lon: float, min_score: int = 65) -> dict:
    """Mejores ventanas de los próximos días para una actividad en un punto, con puntuación 0-100 por tramos de 3 h, motivos de las penalizaciones y datos de cada ventana.
    `activity`: senderismo, ciclismo, dron, colada, estrellas o playa."""
    return await _call("GET", "/api/activity", params={"activity": activity, "lat": lat, "lon": lon, "min_score": min_score})


@mcp.tool()
async def reverse_geocode(lat: float, lon: float) -> dict:
    """Nombre del sitio de unas coordenadas (municipio, comarca, región) y su locator Maidenhead."""
    return await _call("GET", "/api/reverse", params={"lat": lat, "lon": lon})


@mcp.tool()
async def get_snapshot(points: list[dict]) -> list[dict]:
    """Instantánea (temperatura, racha, lluvia 24 h, confianza) de hasta 15 puntos [{lat, lon}, …] de una vez: ideal para comparar lugares."""
    pts = ";".join(f"{p['lat']},{p['lon']}" for p in points[:15])
    return await _call("GET", "/api/snapshot", params={"pts": pts})


@mcp.tool()
async def get_my_location(ctx: Context) -> dict:
    """«Mi ubicación» guardada en tu cuenta (la que fijas en la web con el botón Mi ubicación): {lat, lon, name} o null. Requiere iniciar sesión (OAuth)."""
    s = await _as(_need_who(ctx), "GET", "/api/me/settings")
    return {"home": s.get("home"), "email": s.get("email")}


@mcp.tool()
async def set_my_location(ctx: Context, lat: float | None = None, lon: float | None = None, name: str | None = None, clear: bool = False) -> dict:
    """Guarda (lat+lon, name opcional) o borra (`clear=true`) tu ubicación. La usan el asistente y get_forecast_here. Requiere OAuth."""
    body = {"home": None} if clear else {"home": {"lat": lat, "lon": lon, "name": name}}
    if not clear and (lat is None or lon is None):
        raise ErrorLegible("Indica lat y lon, o clear=true para borrarla")
    s = await _as(_need_who(ctx), "PUT", "/api/me/settings", json=body)
    return {"home": s.get("home")}


@mcp.tool()
async def get_forecast_here(ctx: Context, with_air: bool = False) -> dict:
    """Datos de modelos y observaciones (con `por_modelo`) de TU ubicación guardada; con `with_air=true` añade aire/UV/polen. Requiere OAuth y tener ubicación (set_my_location)."""
    w = _need_who(ctx)
    home = (await _as(w, "GET", "/api/me/settings")).get("home")
    if not home:
        raise ErrorLegible("No tienes ubicación guardada: usa set_my_location o el botón «Mi ubicación» de la web")
    out = {"ubicacion": home, "pronostico": await _call("GET", "/api/raw", params={"lat": home["lat"], "lon": home["lon"]})}
    if with_air:
        out["aire"] = await _call("GET", "/api/air", params={"lat": home["lat"], "lon": home["lon"]})
    return out


@mcp.tool()
async def get_account_settings(ctx: Context) -> dict:
    """Tus ajustes de la cuenta: IA interna sí/no, proveedor, modelo, qué claves hay guardadas (nunca su valor) y tu ubicación. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/me/settings")


@mcp.tool()
async def set_ai_settings(ctx: Context, ai_enabled: bool | None = None, provider: Literal["server", "openrouter", "openai", "anthropic"] | None = None, model: str | None = None) -> dict:
    """Cambia tus ajustes de IA (activar/desactivar, proveedor, modelo). Las claves se guardan solo desde la web (no pasan por el MCP). Requiere OAuth."""
    body = {k: v for k, v in {"ai_enabled": ai_enabled, "provider": provider, "model": model}.items() if v is not None}
    return await _as(_need_who(ctx), "PUT", "/api/me/settings", json=body)


@mcp.tool()
async def generate_ai_forecast(ctx: Context, lat: float | None = None, lon: float | None = None, place: str | None = None) -> dict:
    """Pide la lectura redactada por la IA de tu cuenta (tu proveedor y modelo de Ajustes) para un lugar (`place` o lat+lon). CONSUME TOKENS de ese proveedor; la
    lectura vigente (3 h) se reutiliza sin coste. Requiere OAuth."""
    params = {"place": place} if place else {"lat": lat, "lon": lon}
    return await _as(_need_who(ctx), "GET", "/api/forecast/ai", params=params)


@mcp.tool()
async def driving_brief(lat: float, lon: float, radio: str | None = None) -> dict:
    """Resumen AL VOLANTE (modo coche / CarPlay) en un punto: lluvia de la próxima hora, rachas fuertes, avisos oficiales y, con `radio`,
    en qué frecuencia FM (o bloque DAB+) se oye aquí. `frase` está lista para leerla en voz alta."""
    return await _call("GET", "/api/coche/resumen", params={k: v for k, v in {"lat": lat, "lon": lon, "radio": radio}.items() if v is not None})


@mcp.tool()
async def daily_report(lat: float, lon: float, name: str | None = None, activities: bool = True, electricity: bool = False) -> dict:
    """PARTE DEL DÍA de un lugar (lo mismo que llega cada mañana con la alerta «parte»): mínima y máxima, lluvia y su probabilidad, racha,
    aviso oficial, la mejor actividad de hoy y, con electricity=true, las 2 h de luz más baratas. Para recibirlo cada mañana, crea una alerta
    tipo «parte» con create_alert."""
    return await _call("GET", "/api/parte-del-dia", params={"lat": lat, "lon": lon, "nombre": name, "actividades": activities, "luz": electricity})


@mcp.tool()
async def offline_pack(lat: float, lon: float, name: str | None = None, radius_km: float = 30, altitude: float | None = None) -> dict:
    """PAQUETE SIN CONEXIÓN de una zona (para ir a un sitio sin cobertura): previsión, avisos, sol, mar, parte de montaña (con altitude),
    repetidores en radius_km (frecuencia, desplazamiento, tono), emisoras FM y DAB+ que llegan. `resumen` lo describe en una frase."""
    body = {"lat": lat, "lon": lon, "nombre": name, "radio_km": radius_km, "altitud": altitude}
    return await _call("POST", "/api/paquete-zona", json={k: v for k, v in body.items() if v is not None})


@mcp.tool()
async def today_overview(lat: float, lon: float, name: str | None = None, places: list[dict] | None = None, activities: bool = True) -> dict:
    """PANORAMA DE HOY en una sola consulta (lo que usa la pantalla Hoy de la app): previsión, lectura de IA ya generada, astro, avisos,
    mar, precisión y ventanas de actividades del punto, y previsión de otros lugares (`places`: [{id, lat, lon, name}] o [{id, place}],
    ≤12). Cada sección es la respuesta de su ruta; las que fallan salen en `errores`."""
    body = {"casa": {"id": "casa", "lat": lat, "lon": lon, "name": name}, "lugares": places or [], "ajustes": False,
            "actividades": None if activities else []}
    return await _call("POST", "/api/inicio", json={k: v for k, v in body.items() if v is not None})


@mcp.tool()
async def service_performance(days: int = 14, route: str | None = None) -> dict:
    """Rendimiento de Meteo Guilda: rutas de la API más lentas desde el último arranque (mediana, p95 y máximo en ms), histórico diario
    (de una ruta como «GET /api/forecast» o de todas) y métricas de la app de iPhone por build (arranque, segundos hasta ver datos en Hoy
    con red y desde lo guardado, bloqueos, peticiones). `frase` lo resume."""
    return await _call("GET", "/api/rendimiento", params={k: v for k, v in {"dias": days, "ruta": route}.items() if v is not None})


@mcp.tool()
async def ask_assistant(ctx: Context, question: str, lat: float | None = None, lon: float | None = None, name: str | None = None,
                        voice: bool = False) -> dict:
    """Pregunta al asistente de Meteo Guilda (tu proveedor y modelo de Ajustes; consume tokens). Recibe los datos reales del lugar (lat+lon) y de tu ubicación
    guardada: «¿qué tiempo hace aquí?» usa tu ubicación. Con voice=true responde corto para leer en voz alta (campo «voz»). Requiere OAuth."""
    body = {"messages": [{"role": "user", "content": question}], "lat": lat, "lon": lon, "name": name, "modo": "voz" if voice else None}
    return await _as(_need_who(ctx), "POST", "/api/assistant", json={k: v for k, v in body.items() if v is not None})


# ---------- Resto de la API: satélites, perfil, cuaderno y cuenta ----------
@mcp.tool()
async def server_status() -> dict:
    """Estado del servicio ({ok, db})."""
    return await _call("GET", "/api/health")


@mcp.tool()
async def list_satellites(ctx: Context = None) -> Any:
    """Satélites de aficionados y de interés (ISS, etc.) con su identificador NORAD, para pasar a satellite_passes."""
    return await _quiza_enlace(ctx, "satelites", await _call("GET", "/api/satellites"))


@mcp.tool()
async def profile_get(key: str | None = None) -> dict:
    """Ajustes sincronizados del perfil de la clave del cuaderno: favoritos y QTH {favs, qth}. Es lo que usa la web con «sincronización»."""
    return await _call("GET", "/api/profile", headers=_auth(key))


@mcp.tool()
async def profile_set(favs: list[dict] | None = None, qth: dict | None = None, key: str | None = None) -> dict:
    """Guarda en el perfil de la clave del cuaderno los favoritos (lista de {name, lat, lon, sub?, pinned?}) y/o el QTH {lat, lon, locator?, call?}.
    Los campos que no pases se conservan."""
    cur = (await _call("GET", "/api/profile", headers=_auth(key))).get("settings") or {}
    if favs is not None:
        cur["favs"] = favs
    if qth is not None:
        cur["qth"] = qth
    return await _call("PUT", "/api/profile", headers=_auth(key), json=cur)


@mcp.tool()
async def logbook_worked(call: str, key: str | None = None) -> dict:
    """¿Ya has trabajado este indicativo? Devuelve los contactos anteriores (duplicados)."""
    return await _call("GET", "/api/qso/worked", headers=_auth(key), params={"call": call})


@mcp.tool()
async def logbook_update(qso_id: int, notes: str | None = None, name: str | None = None, grid: str | None = None, rst_sent: str | None = None,
                         rst_rcvd: str | None = None, qsl_sent: bool | None = None, qsl_rcvd: bool | None = None, key: str | None = None) -> dict:
    """Edita un contacto del cuaderno (notas, nombre, locator, RST, QSL). Solo cambian los campos que pases."""
    body = {k: v for k, v in {"notes": notes, "name": name, "grid": grid, "rst_sent": rst_sent, "rst_rcvd": rst_rcvd, "qsl_sent": qsl_sent, "qsl_rcvd": qsl_rcvd}.items() if v is not None}
    return await _call("PATCH", f"/api/qso/{qso_id}", headers=_auth(key), json=body)


class _Confirmacion(BaseModel):
    confirmar: bool = Field(description="Marca la casilla para confirmar el borrado.")


async def _confirmar_borrado(ctx: Context, qso_id: int, key: str | None = None):
    """Pregunta a la PERSONA (elicitación) antes de borrar. Con clientes del protocolo 2026-07-28 la pregunta viaja en la respuesta
    (`input_required`) y el cliente repite la llamada; con los anteriores, como petición del servidor en mitad de la llamada (lo hace el SDK 2).
    Si el cliente no sabe preguntar, se fía de su propia aprobación (la herramienta lleva destructiveHint)."""
    cap = ctx.client_capabilities
    el = cap.elicitation if cap is not None else None
    if el is None or (el.form is None and el.url is not None):
        return _Confirmacion(confirmar=True)
    que = f"el contacto {qso_id}"
    try:
        for q in await _call("GET", "/api/qso", headers=_auth(key), params={"limit": 1000}):
            if q.get("id") == qso_id:
                que = f"el contacto con {q['call']} del {str(q['qso_at'])[:16].replace('T', ' ')} UTC ({q.get('band') or '¿banda?'}, {q.get('mode') or '¿modo?'})"
                break
    except Exception:  # noqa: BLE001  (si no se puede leer, se pregunta igual con el número)
        pass
    return Elicit(f"Radio Guilda va a borrar del cuaderno {que}. No se puede deshacer. ¿Lo confirmas?", _Confirmacion)


_confirmar_borrado.__annotations__ = {"ctx": Context, "qso_id": int, "key": str | None}


@mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True, read_only_hint=False))
async def logbook_delete(qso_id: int, key: str | None = None,
                         confirmacion: Annotated[ElicitationResult[_Confirmacion], Resolve(_confirmar_borrado)] = None) -> dict:
    """Borra un contacto del cuaderno (no se puede deshacer). Antes pide confirmación a la persona si el cliente lo admite."""
    datos = confirmacion.data if isinstance(confirmacion, AcceptedElicitation) else confirmacion
    if not isinstance(datos, _Confirmacion) or not datos.confirmar:
        raise ErrorLegible("No se ha borrado nada: la persona no lo ha confirmado.")
    await _call("DELETE", f"/api/qso/{qso_id}", headers=_auth(key))
    return {"borrado": qso_id}


@mcp.tool()
async def list_ai_models(ctx: Context, provider: Literal["server", "openrouter", "openai", "anthropic"]) -> dict:
    """Modelos que ofrece un proveedor de IA (con tu clave guardada, si el proveedor la usa). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/me/models", params={"provider": provider})


@mcp.tool()
async def test_ai_connection(ctx: Context) -> dict:
    """Prueba tu configuración de IA (proveedor, modelo y clave) con una llamada mínima: {ok, modelo, ms} o {ok:false, error}. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/me/test")


# ---------- Alertas de radio y salidas, y rutas guardadas (de la cuenta: OAuth) ----------
@mcp.tool()
async def list_alerts(ctx: Context) -> dict:
    """Tus alertas de radio y salidas (tropo VHF/UHF, HF, pasos de satélite, tiempo en un lugar o en una ruta guardada), tus límites (tope de avisos al día y
    horario de silencio), lo último que se te envió, cuántos dispositivos las reciben y el catálogo de tipos y parámetros. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/alertas")


@mcp.tool()
async def create_alert(ctx: Context, tipo: Literal["tropo", "hf", "satelite", "meteo", "ruta", "parte", "actividad", "mar", "es", "energia", "montana", "luz"], params: dict,
                       nombre: str | None = None) -> dict:
    """Crea una alerta que te llega como notificación push a tus dispositivos (actívalas antes en la web, Ajustes → Avisos). `params` según `tipo`:
    tropo {lat, lon, nombre?, nivel: "super-refracción"|"conducto"} ·
    hf {modo: "mejora"|"tormenta"|"banda", sfi_min, kp_max, kp_min; para "banda": banda ("160 m"…"10 m"), nivel ("buena"|"abierta"), lat, lon, nombre?} ·
    satelite {norad: [ids, máx. 5], lat, lon, nombre?, min_el, antelacion_min} ·
    meteo {lat, lon, nombre?, variable: viento|racha|lluvia|oleaje|helada|calor|nieve|aviso, umbral (km/h, mm, m; helada: °C, salta si la mínima BAJA hasta él;
    calor °C; nieve cm en 24 h; aviso: nivel 1-3)} · ruta {ruta_id (de list_saved_routes), variable, umbral} · parte {lat, lon, nombre?, hora (0-23)} ·
    actividad {actividad_id (de my_activities, con lugar)} · mar {lat, lon, nombre?, actividad: baño|kayak|paddle|vela|surf|pesca, orientacion_mar?} ·
    es {lat, lon, nombre?, banda: "6m"|"4m"|"2m"} (esporádica E en el salto desde ese QTH, con spots de PSKReporter; como mucho cada 3 h) ·
    energia {lat, lon, nombre?, kwp, inclinacion, orientacion (180 = sur), consumo_kwh, duracion_h, hora (0-23)} (la mejor franja de mañana, una vez al día) ·
    montana {lat, lon, nombre?, altitud?, variable: nieve|cota|viento|aludes, umbral (cm en 24 h | m, salta si la cota BAJA hasta él | km/h | nivel 1-5)} ·
    luz {modo: barata (cuando empieza el bloque más barato del día) | umbral (precio ≤ umbral €/kWh) | manana (resumen de mañana desde `hora`),
    umbral, duracion_h (1-6), hora (0-23)} (PVPC peninsular, una vez al día).
    Cada alerta avisa como mucho una vez al día (los satélites, una por paso). Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/alertas", json={"tipo": tipo, "params": params, "nombre": nombre})


@mcp.tool()
async def update_alert(ctx: Context, alert_id: int, active: bool | None = None, name: str | None = None) -> dict:
    """Pausa (`active=false`), reanuda o renombra una alerta. Requiere OAuth."""
    return await _as(_need_who(ctx), "PATCH", f"/api/alertas/{alert_id}", json={"activa": active, "nombre": name})


@mcp.tool()
async def delete_alert(ctx: Context, alert_id: int) -> dict:
    """Borra una alerta. Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/alertas/{alert_id}")


@mcp.tool()
async def set_alert_limits(ctx: Context, max_per_day: int | None = None, quiet_from_hour: int | None = None, quiet_to_hour: int | None = None,
                           timezone: str | None = None, no_quiet_hours: bool = False) -> dict:
    """Tus límites de alertas: tope de avisos al día entre todas (1-30) y horario de silencio (horas 0-23 en tu zona, p. ej. 23 a 7; `no_quiet_hours=true` lo quita).
    Lo que cae en el silencio no se manda y se vuelve a mirar después. Requiere OAuth."""
    body = {"max_dia": max_per_day, "silencio_desde": quiet_from_hour, "silencio_hasta": quiet_to_hour, "zona": timezone, "sin_silencio": no_quiet_hours}
    return await _as(_need_who(ctx), "PUT", "/api/alertas/prefs", json=body)


@mcp.tool()
async def check_alert(ctx: Context, alert_id: int) -> dict:
    """Evalúa ahora una alerta SIN mandar nada: si saltaría, con qué texto, y si la frenarían el silencio o el tope diario. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", f"/api/alertas/{alert_id}/comprobar")


# ---------- Conversaciones con el asistente guardadas en la cuenta (OAuth) ----------
@mcp.tool()
async def list_conversations(ctx: Context, query: str | None = None, limit: int = 20) -> dict:
    """Tus conversaciones con el asistente de Guilda guardadas en la cuenta (desde la app de iPhone o la web): título, fijada, número de mensajes,
    primera pregunta y última respuesta. `query` busca en el título y el texto. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/conversaciones", params={"q": query or "", "limite": max(1, min(limit, 200))})


@mcp.tool()
async def get_conversation(ctx: Context, conversation_id: str) -> dict:
    """Una conversación completa con el asistente (mensajes de texto con fecha, modelo y fuentes; las fotos no se guardan). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", f"/api/conversaciones/{conversation_id}")


@mcp.tool()
async def update_conversation(ctx: Context, conversation_id: str, title: str | None = None, pinned: bool | None = None) -> dict:
    """Renombra (`title`; vacío vuelve a la primera pregunta) o fija/desfija (`pinned`) una conversación guardada. Requiere OAuth."""
    return await _as(_need_who(ctx), "PATCH", f"/api/conversaciones/{conversation_id}", json={"titulo": title, "fijada": pinned})


@mcp.tool()
async def delete_conversation(ctx: Context, conversation_id: str) -> dict:
    """Borra una conversación guardada en la cuenta (no toca la copia de los dispositivos). Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/conversaciones/{conversation_id}")


@mcp.tool()
async def import_gpx(ctx: Context, gpx: str, name: str | None = None, mode: Literal["foot", "car"] = "foot") -> dict:
    """Guarda una ruta desde el TEXTO de un fichero GPX (track o route): conserva la traza real (hasta 600 puntos) para el planificador,
    los partes y las alertas de ruta. Sin `name` usa el del GPX. Con un nombre que ya existe, la sustituye. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/rutas/gpx", json={"gpx": gpx, "nombre": name, "modo": mode})


@mcp.tool()
async def import_route(ctx: Context, text: str | None = None, url: str | None = None, name: str | None = None,
                       mode: Literal["foot", "car"] = "foot") -> dict:
    """Importa una ruta de Wikiloc, Strava, Komoot, Garmin, AllTrails… y la guarda en tu cuenta: `text` con el contenido del fichero
    (GPX, KML, TCX o GeoJSON) o `url` con un ENLACE DIRECTO al fichero (también KMZ). Las páginas de Wikiloc/Strava/Komoot piden sesión y no
    se pueden bajar: la respuesta explica cómo hacerlo. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/rutas/importar", json={"texto": text, "url": url, "nombre": name, "modo": mode})


@mcp.tool()
async def my_recorded_activities(ctx: Context) -> dict:
    """Tus recorridos GRABADOS con la app (modo Strava): nombre, deporte, fecha, distancia, tiempo en movimiento, ritmo, desnivel y el
    tiempo que hizo, más los totales de 7 días, 30 días y el año. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/recorridos")


@mcp.tool()
async def recorded_activity(ctx: Context, activity_id: int, include_track: bool = False) -> dict:
    """Un recorrido grabado: estadísticas, parciales por km y lo que midieron las estaciones al empezar, a mitad y al acabar.
    Con `include_track`, también la traza [[lat, lon, ele, segundos]]. Requiere OAuth."""
    r = await _as(_need_who(ctx), "GET", f"/api/recorridos/{activity_id}")
    if not include_track:
        r.pop("traza", None)
    return r


@mcp.tool()
async def upload_recorded_activity(ctx: Context, text: str, name: str | None = None, sport: Literal["pie", "carrera", "bici"] = "pie") -> dict:
    """Sube una actividad hecha con otra app (Strava, Garmin, Wikiloc…) desde el TEXTO de su fichero GPX/TCX/KML con horas: calcula
    distancia, ritmo, desnivel y parciales (cada <trkseg> nuevo cuenta como pausa), y busca lo que midieron las estaciones si es de los últimos días. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/recorridos", json={"texto": text, "nombre": name, "deporte": sport})


@mcp.tool()
async def recorded_activity_gpx(ctx: Context, activity_id: int) -> dict:
    """El recorrido grabado como GPX (texto) para subirlo a Strava, Wikiloc, Komoot o un GPS. Requiere OAuth."""
    r = await _as(_need_who(ctx), "GET", f"/api/recorridos/{activity_id}/gpx")
    return {"gpx": r.get("texto", "")}


@mcp.tool()
async def save_activity_as_route(ctx: Context, activity_id: int, name: str | None = None) -> dict:
    """Guarda un recorrido grabado como RUTA (con su traza real) para planificar la próxima vez con la previsión, los partes y las alertas.
    Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", f"/api/recorridos/{activity_id}/ruta", json={"nombre": name})


@mcp.tool()
async def delete_recorded_activity(ctx: Context, activity_id: int) -> dict:
    """Borra un recorrido grabado. Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/recorridos/{activity_id}")


@mcp.tool()
async def create_trip_briefing(ctx: Context, route_id: int | None = None, waypoints: list[dict] | None = None, depart_iso: str | None = None,
                               mode: Literal["foot", "car"] = "foot", title: str | None = None, group: str | None = None,
                               plan_b: str | None = None, notes: str | None = None) -> dict:
    """Crea un PARTE DE SALIDA para el grupo y devuelve un ENLACE PÚBLICO (cualquiera que lo tenga lo ve, sin cuenta; caduca en 7 días):
    hora de salida y llegada, hora límite para darse la vuelta, ocaso y margen de luz, tramos críticos, equipo, avisos oficiales, plan B y
    tabla de tiempo a la hora de paso. Ruta por `route_id` (tuya, requiere OAuth) o `waypoints` [{lat, lon, nombre?}]. Avisa a la persona de que
    el enlace es público antes de compartirlo."""
    body = {"ruta_id": route_id, "waypoints": waypoints or [], "salida": depart_iso, "modo": mode, "titulo": title, "grupo": group,
            "plan_b": plan_b, "notas": notes}
    who = _who(ctx)
    res = await (_as(who, "POST", "/api/partes", json=body) if who else _call("POST", "/api/partes", json=body))
    res.get("parte", {}).pop("geometria", None)
    return res


@mcp.tool()
async def list_trip_briefings(ctx: Context) -> dict:
    """Tus partes de salida vigentes (enlace, título, fecha, caducidad). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/partes")


@mcp.tool()
async def log_outing(ctx: Context, name: str, start_iso: str, end_iso: str | None = None, route_id: int | None = None,
                     waypoints: list[dict] | None = None, mode: Literal["foot", "car"] = "foot", rating: int | None = None,
                     turned_back: bool = False, notes: str | None = None) -> dict:
    """Apunta una salida en tu DIARIO. Si es en las próximas 72 h (o acaba de empezar) guarda lo que prevé la previsión en cada punto a su hora
    de paso, para compararlo luego con lo medido (review_outing). `rating` 1 (mala) … 5 (perfecta); `turned_back` si te diste la vuelta.
    Ruta por `route_id` (list_saved_routes) o `waypoints` [{lat, lon}]. Requiere OAuth."""
    body = {"nombre": name, "inicio": start_iso, "fin": end_iso, "ruta_id": route_id, "modo": mode, "valoracion": rating,
            "vuelta": turned_back, "notas": notes, "muestras": [{"lat": w["lat"], "lon": w["lon"]} for w in (waypoints or [])]}
    return await _as(_need_who(ctx), "POST", "/api/diario", json=body)


@mcp.tool()
async def list_outings(ctx: Context) -> dict:
    """Tu diario de salidas: nombre, fechas, valoración, si te diste la vuelta y el veredicto del repaso. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/diario")


@mcp.tool()
async def update_outing(ctx: Context, outing_id: int, rating: int | None = None, turned_back: bool | None = None, notes: str | None = None,
                        end_iso: str | None = None) -> dict:
    """Valora (1-5), marca si te diste la vuelta, cambia notas o la hora de fin de una salida del diario. Requiere OAuth."""
    body = {k: v for k, v in {"valoracion": rating, "vuelta": turned_back, "notas": notes, "fin": end_iso}.items() if v is not None}
    return await _as(_need_who(ctx), "PATCH", f"/api/diario/{outing_id}", json=body)


@mcp.tool()
async def review_outing(ctx: Context, outing_id: int) -> dict:
    """Repaso de una salida: compara lo previsto con lo que midieron las estaciones oficiales y APRS cercanas (≤ 20 km, ±45 min de cada hora
    de paso) y da un veredicto en una frase. Se guarda. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", f"/api/diario/{outing_id}/repaso")


@mcp.tool()
async def delete_outing(ctx: Context, outing_id: int) -> dict:
    """Borra una salida del diario. Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/diario/{outing_id}")


@mcp.tool()
async def my_outdoor_limits(ctx: Context) -> dict:
    """Tus límites según tu diario: rachas, frío y lluvia previstos con los que disfrutaste (valoración 4-5) o te diste la vuelta (1-2 o vuelta).
    Orientativo. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/diario/limites")


@mcp.tool()
async def report_observation(ctx: Context, kind: Literal["despejado", "nubes", "llovizna", "lluvia", "chubasco", "nieve", "aguanieve", "granizo", "niebla",
                                                        "tormenta", "viento", "helada", "calima"],
                             lat: float, lon: float, intensity: int | None = None, text: str | None = None) -> dict:
    """Envía una observación de lo que la persona ve AHORA donde está («aquí graniza»). `intensity` 1 débil, 2 moderada, 3 fuerte; `text` ≤ 140.
    Las demás personas la ven 6 h, con la posición redondeada a ~1 km y sin su nombre. Confirma con la persona antes de enviarla. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/observaciones", json={"tipo": kind, "lat": lat, "lon": lon, "intensidad": intensity, "texto": text})


@mcp.tool()
async def get_user_reports(lat: float, lon: float, km: float = 30, hours: float = 6) -> dict:
    """Observaciones enviadas por personas cerca de un punto en las últimas horas (máx. 6): tipo (lluvia, nieve, granizo, niebla…), intensidad,
    texto, hace cuántos minutos, distancia y si hay foto, con un resumen en una frase. Complementa a get_nearby_observations (estaciones)."""
    return await _call("GET", "/api/observaciones", params={"lat": lat, "lon": lon, "km": min(max(km, 1), 150), "horas": min(max(hours, 0.5), 6)})


@mcp.tool()
async def find_activation_spots(lat: float, lon: float, km: float = 25, program: Literal["sota", "pota", "todos"] = "todos",
                                query: str | None = None) -> dict:
    """Cumbres SOTA y parques POTA cerca de un punto (o por nombre con `query`): referencia, nombre, altitud, puntos, distancia y locator."""
    return await _call("GET", "/api/activacion/cerca", params={"lat": lat, "lon": lon, "km": min(max(km, 1), 100), "programa": program, "q": query})


@mcp.tool()
async def plan_activation(reference: str | None = None, lat: float | None = None, lon: float | None = None) -> dict:
    """Informe de activación SOTA/POTA para una referencia (p. ej. "EA3/BC-001" o "ES-0140") o un punto: veredicto, mejor tramo de 3 h en 48 h
    (HF, VHF tropo, satélites y tiempo para la antena), temperatura en la cumbre, repetidores al alcance, frecuencias de llamada, reglas y material."""
    res = await _call("GET", "/api/activacion", params={"ref": reference, "lat": lat, "lon": lon})
    res["tramos"] = (res.get("tramos") or [])[:8]
    return res


@mcp.tool()
async def forecast_at(lat: float, lon: float, time_iso: str) -> dict:
    """El tiempo en un lugar a una hora concreta (hasta 5 días; ISO 8601 con zona): cielo, temperatura, lluvia y % de modelos que la dan, viento,
    rachas, confianza, consejos (paraguas, abrigo…) y avisos oficiales vigentes a esa hora. Para «¿necesito paraguas para la cena del jueves?»."""
    return await _call("GET", "/api/prevision/momento", params={"lat": lat, "lon": lon, "hora": time_iso})


@mcp.tool()
async def forecast_at_many(moments: list[dict]) -> dict:
    """Lo mismo que forecast_at para hasta 20 momentos a la vez: [{"lat", "lon", "hora" (ISO), "id"?}] (como mucho 8 lugares distintos).
    Útil para repasar las citas de una agenda: manda solo lugar y hora, nunca títulos ni asistentes."""
    return await _call("POST", "/api/prevision/momento", json={"momentos": moments})


@mcp.tool()
async def my_activities(ctx: Context) -> dict:
    """Tus actividades con TUS límites (temperatura, viento, rachas, lluvia, % de modelos con lluvia, nubes, humedad, tormenta), franja horaria,
    días, duración mínima, lugar y si te avisa; más las plantillas para crear otras. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/actividades")


@mcp.tool()
async def save_activity(ctx: Context, name: str, limits: dict | None = None, template: str | None = None, from_hour: int | None = None,
                        to_hour: int | None = None, days: list[int] | None = None, min_hours: int | None = None, lat: float | None = None,
                        lon: float | None = None, place_name: str | None = None, notify: bool | None = None, activity_id: int | None = None) -> dict:
    """Crea (o, con `activity_id`, cambia) una actividad tuya. `limits`: {temp_min, temp_max, viento_max (km/h), racha_max (km/h), lluvia_max (mm/3 h),
    prob_lluvia_max (%), nubes_max (%), humedad_max (%), sin_tormenta (bool)}; o `template` (senderismo, ciclismo, dron, colada, estrellas, playa)
    para copiar sus límites. Franja en hora local (from_hour–to_hour), `days` 0 = lunes … 6 = domingo. `notify` (necesita lugar) avisa cuando se abre
    una franja buena en las próximas 36 h. Requiere OAuth."""
    who = _need_who(ctx)
    lugar = {"lat": lat, "lon": lon, "nombre": place_name} if lat is not None and lon is not None else None
    if activity_id is not None:
        body = {k: v for k, v in {"nombre": name, "limites": limits, "desde": from_hour, "hasta": to_hour, "dias": days, "duracion_h": min_hours,
                                  "lugar": lugar, "avisar": notify}.items() if v is not None}
        return await _as(who, "PATCH", f"/api/actividades/{activity_id}", json=body)
    body = {"nombre": name, "limites": limits, "base": template, "dias": days if days is not None else list(range(7)), "duracion_h": min_hours or 2,
            "lugar": lugar, "avisar": bool(notify)}
    body |= {k: v for k, v in (("desde", from_hour), ("hasta", to_hour)) if v is not None}      # sin ellas, la franja de la plantilla (o 8–20)
    return await _as(who, "POST", "/api/actividades", json=body)


@mcp.tool()
async def delete_activity(ctx: Context, activity_id: int) -> dict:
    """Borra una de tus actividades (y su aviso). Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/actividades/{activity_id}")


@mcp.tool()
async def best_windows(ctx: Context, activity_id: int | None = None, lat: float | None = None, lon: float | None = None) -> dict:
    """Franjas de los próximos 5 días en que se cumplen TODOS tus límites. Con `activity_id`, las mejores de esa actividad (en su lugar o en lat/lon,
    con lo que falla si no hay ninguna); sin él, la próxima franja buena de cada una de tus actividades por orden de llegada. Requiere OAuth."""
    who = _need_who(ctx)
    params = {k: v for k, v in {"lat": lat, "lon": lon}.items() if v is not None}
    if activity_id is not None:
        return await _as(who, "GET", f"/api/actividades/{activity_id}/ventanas", params=params)
    return await _as(who, "GET", "/api/actividades/mejor", params=params)


@mcp.tool()
async def try_activity_limits(lat: float, lon: float, limits: dict | None = None, template: str | None = None, from_hour: int = 8, to_hour: int = 20,
                              days: list[int] | None = None, min_hours: int = 2) -> dict:
    """Como best_windows pero con límites sin guardar (no hace falta cuenta): franjas de 5 días en ese lugar que cumplen `limits` o los de `template`."""
    act = {"nombre": "Prueba", "limites": limits, "base": template, "desde": from_hour, "hasta": to_hour, "dias": days if days is not None else list(range(7)),
           "duracion_h": min_hours}
    return await _call("POST", "/api/actividades/probar", json={"actividad": act, "lat": lat, "lon": lon})


@mcp.tool()
async def list_saved_routes(ctx: Context) -> dict:
    """Tus rutas guardadas (nombre, modo y puntos de paso): para las alertas de ruta y el planificador de salidas. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/rutas")


@mcp.tool()
async def save_route(ctx: Context, name: str, waypoints: list[dict], mode: Literal["foot", "car", "sea"] = "foot") -> dict:
    """Guarda una ruta con nombre: `waypoints` = 2-10 puntos {lat, lon, nombre?}; `mode` foot (a pie/monte), car (carretera) o sea (navegación, en línea recta).
    Con un nombre que ya existe, la sustituye. Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", "/api/rutas", json={"nombre": name, "modo": mode, "waypoints": waypoints})


@mcp.tool()
async def delete_saved_route(ctx: Context, route_id: int) -> dict:
    """Borra una ruta guardada y las alertas que dependían de ella. Requiere OAuth."""
    return await _as(_need_who(ctx), "DELETE", f"/api/rutas/{route_id}")


# ---------- Cuaderno conectado con LoTW, eQSL y QRZ (las credenciales solo se guardan en la web) ----------
@mcp.tool()
async def qsl_services_status(ctx: Context) -> dict:
    """Qué servicios de confirmación tienes conectados (LoTW, eQSL, QRZ), su usuario y su último resultado. Las credenciales NO se pueden ver ni
    guardar por aquí: se escriben solo en la web (Radio → Cuaderno → Servicios). Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/qsl/servicios")


@mcp.tool()
async def qsl_upload(ctx: Context, service: Literal["lotw", "eqsl", "qrz"], key: str | None = None) -> dict:
    """Sube al servicio (LoTW, eQSL o QRZ) los contactos del cuaderno que aún no se le han enviado (hasta 300 por llamada). Necesita el servicio conectado
    en la web y la clave del cuaderno (`key` o MG_LOGBOOK_KEY). Requiere OAuth."""
    return await _as(_need_who(ctx), "POST", f"/api/qsl/{service}/subir", headers=_auth(key))


@mcp.tool()
async def qsl_import_confirmations(ctx: Context, service: Literal["lotw", "eqsl", "qrz"], from_scratch: bool = False, key: str | None = None) -> dict:
    """Baja las confirmaciones (QSL recibidas) del servicio desde la última vez (o todas con `from_scratch`) y las marca en el cuaderno: {descargadas,
    confirmados_nuevos, sin_pareja}. Requiere OAuth y la clave del cuaderno."""
    return await _as(_need_who(ctx), "POST", f"/api/qsl/{service}/confirmaciones", headers=_auth(key), params={"desde_cero": from_scratch or None})


# ---------- Verificación de modelos («Quién acierta más») ----------
@mcp.tool()
async def model_accuracy(lat: float, lon: float, days: int = 30) -> dict:
    """Qué modelo ha acertado más la temperatura a 24 h en la zona (lugar extra verificado a ≤ 5 km o lugar principal a ≤ 60 km), en los últimos `days`
    días (7-90), frente a estaciones oficiales. `disponible=false` si aún no hay datos."""
    return await _call("GET", "/api/precision", params={"lat": lat, "lon": lon, "dias": days})


@mcp.tool()
async def forecast_reliability(lat: float, lon: float) -> dict:
    """Cuánto fiarse de la previsión de Guilda cerca del punto (lugar verificado a ≤ 60 km, últimos 30 días, a 24 h, frente a estaciones oficiales):
    error típico de temperatura (°C) y viento (km/h), % de horas en que acierta si llueve o no, mejora frente a la media simple de los modelos,
    mejor modelo por variable, puntuación de la probabilidad de lluvia y los pesos de viento y lluvia aprendidos allí."""
    return await _call("GET", "/api/fiabilidad", params={"lat": lat, "lon": lon})


@mcp.tool()
async def official_forecast(lat: float, lon: float) -> dict:
    """Previsión oficial de AEMET del municipio más cercano (≤ 15 km, España): 7 días con mínima, máxima, probabilidad de lluvia (día y tramos
    de 6 h), cielo, viento, racha y cota de nieve, y día a día si coincide con la de Guilda (±2 °C y lo mismo sobre si lloverá)."""
    return await _call("GET", "/api/oficial/aemet", params={"lat": lat, "lon": lon})


@mcp.tool()
async def model_verification_report(ctx: Context, month: str | None = None) -> dict:
    """Informe mensual «Quién acierta más» (`month` = AAAA-MM; por defecto el mes en curso): por cada lugar principal y cada lugar extra tuyo, ranking de
    modelos por error medio de la temperatura a 24 y 12 h, sesgo, % de aciertos a ±2 °C, el ganador y su error del mes anterior; y un ranking general.
    Solo lee lo guardado (no gasta consultas). Requiere OAuth."""
    return await _quiza_enlace(ctx, f"verificacion-{month or 'mes'}", await _as(_need_who(ctx), "GET", "/api/verificacion/informe", params={"mes": month}))


@mcp.tool()
async def get_my_verified_places(ctx: Context) -> dict:
    """Tus lugares extra (hasta 5) en los que se comprueba qué modelo acierta más, con cuántas comparaciones llevan. Requiere OAuth."""
    return await _as(_need_who(ctx), "GET", "/api/verificacion/mis-lugares")


@mcp.tool()
async def set_my_verified_places(ctx: Context, places: list[dict]) -> dict:
    """Sustituye tus lugares extra a verificar: lista de 0-5 {lat, lon, nombre?} (tus favoritos o tu ubicación). Se consultan una vez cada 6 h, solo si la cuota
    de Open-Meteo va holgada, y hacen falta estaciones oficiales a ≤ 25 km para comparar. Requiere OAuth."""
    return await _as(_need_who(ctx), "PUT", "/api/verificacion/mis-lugares", json={"lugares": places})


# ---------- Planificador de salidas por tramos ----------
@mcp.tool()
async def plan_outing(ctx: Context, kind: Literal["monte", "carretera", "mar"] | None = None, route_id: int | None = None, waypoints: list[dict] | None = None,
                      depart_iso: str | None = None, knots: float = 5) -> dict:
    """Planifica una salida por tramos: semáforo de riesgo por tramo (0 verde, 1 ámbar, 2 rojo) con sus motivos, tramos críticos, mejor ventana de salida
    en 36 h y equipo sugerido. `kind`: monte (a pie, con cota de nieve, sensación térmica, niebla y tormentas), carretera (hielo, niebla, viento lateral) o
    mar (línea recta a `knots` nudos, oleaje y viento). Usa `route_id` (ruta guardada; requiere OAuth) o `waypoints` [{lat, lon}…]. Reglas, no IA."""
    body = {"perfil": kind, "ruta_id": route_id, "waypoints": waypoints or [], "depart": depart_iso, "nudos": knots}
    if route_id is not None:
        res = await _as(_need_who(ctx), "POST", "/api/salidas", json=body)
    else:
        res = await _call("POST", "/api/salidas", json=body)
    res.pop("muestras", None)
    return await _quiza_enlace(ctx, "salida", res)


# ---------- APRS en vivo y clúster DX ----------
@mcp.tool()
async def get_aprs_stations(ctx: Context, lat: float | None = None, lon: float | None = None, radius_km: float = 50, south: float | None = None, west: float | None = None,
                            north: float | None = None, east: float | None = None, max_age_min: int = 60) -> Any:
    """Estaciones APRS recientes (última posición de cada una: tipo, velocidad, rumbo, altitud, comentario, hace cuántos minutos) cerca de un punto (lat, lon,
    radius_km) o en un recuadro (south, west, north, east). Cubre 60 km alrededor de los lugares principales."""
    p = {"max_age_min": max_age_min}
    if lat is not None and lon is not None:
        p.update(lat=lat, lon=lon, km=radius_km)
    elif None not in (south, west, north, east):
        p["bbox"] = f"{south},{west},{north},{east}"
    return await _quiza_enlace(ctx, "aprs", await _call("GET", "/api/aprs", params=p))


@mcp.tool()
async def get_dx_spots(band: str | None = None, mode: str | None = None, continent: str | None = None, search: str | None = None, limit: int = 30) -> dict:
    """Spots recientes del clúster DX (fuente pública, caché de 2 min): indicativo DX, frecuencia, banda, modo, comentario, hora UTC, país y quién lo anunció.
    Filtros: band (20m, 40m…), mode (FT8, CW, SSB…), continent (EU, NA, SA, AS, AF, OC, AN), search (indicativo o país)."""
    return await _call("GET", "/api/dxcluster", params={"banda": band, "modo": mode, "continente": continent, "buscar": search, "limite": limit})


class _Bearer:
    """Middleware ASGI: exige `Authorization: Bearer …`. Vale la clave fija MG_MCP_TOKEN (opcional) o un token OAuth emitido por
    /api/oauth/token, que se valida contra /api/oauth/introspect de la API (con caché de 60 s)."""

    def __init__(self, app, token: str | None = None, introspect=None, resource_metadata: str | None = None):
        self.app, self.token, self.introspect, self.resource_metadata = app, token, introspect, resource_metadata
        self._cache: dict[str, tuple[float, dict | None]] = {}

    def _check(self, bearer: str) -> tuple[bool, dict | None]:
        """(¿válido?, identidad). La clave fija vale pero no identifica a nadie; un token OAuth trae {sub, email}."""
        if not bearer:
            return False, None
        if self.token and hmac.compare_digest(bearer, self.token):
            return True, None
        if not self.introspect:
            return False, None
        now = time.monotonic()
        hit = self._cache.get(bearer)
        if hit and hit[0] > now:
            return True, hit[1]
        who = self.introspect(bearer)           # dict {sub, email} o None
        if who:
            if len(self._cache) > 500:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            self._cache[bearer] = (now + 60, who)
            return True, who
        return False, None

    def _valid(self, bearer: str) -> bool:
        return self._check(bearer)[0]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            bearer = auth[7:] if auth.startswith("Bearer ") else ""
            ok, who = await asyncio.to_thread(self._check, bearer)
            # cabeceras internas con la identidad verificada (las que mande el cliente se descartan: no se pueden falsificar)
            scope["headers"] = [(k, v) for k, v in scope["headers"] if not k.lower().startswith(b"x-mg-")]
            if ok and who:
                scope["headers"] += [(b"x-mg-sub", who["sub"].encode()), (b"x-mg-email", (who.get("email") or "").encode())]
            if not ok:
                headers = [(b"content-type", b"text/plain")]
                if self.resource_metadata:
                    headers.append((b"www-authenticate", f'Bearer resource_metadata="{self.resource_metadata}"'.encode()))
                await send({"type": "http.response.start", "status": 401, "headers": headers})
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        await self.app(scope, receive, send)


def _introspector():
    """Función que pregunta a la API si un token OAuth es válido; None si el OAuth no está configurado."""
    if not os.environ.get("MG_OIDC_ISSUER") or not os.environ.get("MG_ADMIN_TOKEN"):
        return None
    api, admin = os.environ.get("MG_API", "http://127.0.0.1:8000"), os.environ["MG_ADMIN_TOKEN"]

    def check(bearer: str) -> dict | None:
        try:
            r = httpx.post(f"{api}/api/oauth/introspect", data={"token": bearer}, headers={"X-Admin-Token": admin}, timeout=5)
            d = r.json() if r.status_code == 200 else {}
            return {"sub": d["sub"], "email": d.get("email") or ""} if d.get("active") and d.get("sub") else None
        except Exception:  # noqa: BLE001
            return None
    return check


def http_app():
    token = os.environ.get("MG_MCP_TOKEN") or None
    introspect = _introspector()
    if not token and not introspect:
        raise SystemExit("Define MG_OIDC_ISSUER (OAuth) o MG_MCP_TOKEN para exponer el MCP por HTTP")
    app = mcp.streamable_http_app(host="0.0.0.0", transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False))
    public = os.environ.get("MG_PUBLIC_URL", "https://radio.guildawork.com").rstrip("/")
    return _Bearer(app, token, introspect, f"{public}/.well-known/oauth-protected-resource/mcp" if introspect else None)


if __name__ == "__main__":
    if "--http" in sys.argv:
        import uvicorn
        uvicorn.run(http_app(), host="0.0.0.0", port=int(os.environ.get("MG_MCP_PORT", "8001")), log_level="warning")
    else:
        mcp.run("stdio")
