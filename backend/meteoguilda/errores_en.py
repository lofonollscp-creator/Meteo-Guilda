"""Mensajes de error que ve la persona (detail de los 4xx/5xx y avisos de la IA) traducidos al inglés.

Se aplican en un manejador de excepciones de main.py cuando la interfaz está en inglés (`Accept-Language: en…` o `?idioma=en`,
el mismo criterio que textos_en.idioma). Lo que no se conoce sale tal cual, en español: nunca se rompe una respuesta por traducir.
"""
from __future__ import annotations

import re
from typing import Callable

EXACTO: dict[str, str] = {
    "Como mucho 8 lugares distintos por consulta": "At most 8 different places per request",
    "Indica algún límite (temperatura, viento, rachas, lluvia…) o parte de una plantilla": "Set at least one limit (temperature, wind, gusts, rain…) or start from a template",
    "La franja horaria no puede empezar y acabar a la misma hora": "The time slot cannot start and end at the same hour",
    "Elige al menos un día de la semana (0 = lunes … 6 = domingo)": "Choose at least one day of the week (0 = Monday … 6 = Sunday)",
    "La temperatura mínima tiene que ser menor que la máxima": "The minimum temperature must be lower than the maximum",
    "Para avisarte, la actividad necesita su lugar": "To notify you, the activity needs its place",
    "Indica el lugar (lat y lon) o guárdalo en la actividad": "Give the place (lat and lon) or save it in the activity",
    "No existe esa actividad": "That activity does not exist",
    "Plantilla desconocida. Opciones: ": "Unknown template. Options: ",
    "Actividad de mar no válida. Opciones: ": "Invalid sea activity. Options: ",
    "Fecha no válida: AAAA-MM-DD o MM-DD": "Invalid date: YYYY-MM-DD or MM-DD",
    "Banda no válida para esporádica E. Opciones: 6m, 4m, 2m": "Invalid band for sporadic E. Options: 6m, 4m, 2m",
    "Fuentes de VHF no disponibles": "VHF sources unavailable",
    "Fuentes de sol y de precio no disponibles ahora": "Solar and price sources unavailable right now",
    "Sin placas (kwp) y fuera de España no hay nada que calcular": "No panels (kwp) and outside Spain: nothing to calculate",
    "Precio de Red Eléctrica no disponible ahora": "Red Eléctrica price unavailable right now",
    "No tienes placas guardadas: usa PUT /api/energia/instalacion": "You have no saved panels: use PUT /api/energia/instalacion",
    "No tienes aparatos guardados: usa PUT /api/energia/aparatos/mios": "You have no saved appliances: use PUT /api/energia/aparatos/mios",
    "El precio fijo debe estar entre 0 y 2 €/kWh": "The fixed price must be between 0 and 2 €/kWh",
    "Indica al menos un aparato": "Give at least one appliance",
    "Indica lat y lon (tu instalación no tiene lugar guardado)": "Give lat and lon (your setup has no saved place)",
    "La foto debe ser JPEG": "The photo must be a JPEG",
    "La foto JPEG está dañada": "The JPEG photo is damaged",
    "Esa foto no existe o ya no se muestra": "That photo does not exist or is no longer shown",
    "No existe esa observación": "That observation does not exist",
    "No encuentro esa referencia SOTA o POTA": "SOTA or POTA reference not found",
    "Indica ref o lat+lon": "Give ref or lat+lon",
    "Ese parte no existe o ha caducado (duran 7 días)": "That trip briefing does not exist or has expired (they last 7 days)",
    "No existe esa salida": "That outing does not exist",
    "Esta salida no tiene horas de paso: no se puede comparar": "This outing has no passing times: it cannot be compared",
    "La salida aún no ha empezado: haz el repaso a la vuelta": "The outing has not started yet: review it when you are back",
    "Nada que cambiar": "Nothing to change",
    # sesión y permisos
    "Inicia sesión": "Please sign in",
    "Petición de otro sitio rechazada": "Request from another site rejected",
    "Servicio no disponible": "Service unavailable",
    "Error interno del asistente": "Internal assistant error",
    "No autorizado": "Not authorised",
    "Falta la clave del cuaderno (Authorization: Bearer <clave>)": "Missing logbook key (Authorization: Bearer <key>)",
    "La IA está desactivada en tus ajustes": "AI is turned off in your settings",
    "Las credenciales de LoTW, eQSL y QRZ solo se guardan desde la web, con tu sesión":
        "LoTW, eQSL and QRZ credentials can only be saved from the web app, while signed in",
    # no encontrado
    "Contacto no encontrado": "QSO not found",
    "El enlace no existe o ha caducado (dura una hora): vuelve a pedir el fichero":
        "The link does not exist or has expired (it lasts one hour): request the file again",
    "Este dispositivo no tiene las notificaciones activadas": "Notifications are not enabled on this device",
    "Lugar desconocido": "Unknown place",
    "Lugar desconocido (usa el de un lugar principal o uno de tus lugares extra)": "Unknown place (use a main place or one of your extra places)",
    "No existe esa alerta": "That alert does not exist",
    "No existe esa conversación": "That conversation does not exist",
    "Identificador de conversación no válido (UUID)": "Invalid conversation id (UUID)",
    "Conversación demasiado larga para guardarla en la cuenta": "Conversation too long to save in your account",
    "Para avisar de una banda hace falta el lugar (lat y lon): la apertura depende de la luz del día allí":
        "A band alert needs the place (lat and lon): the opening depends on daylight there",
    "No existe esa ruta": "That route does not exist",
    "No existe esa ruta guardada": "That saved route does not exist",
    "No existe ese recorrido": "That recorded activity does not exist",
    "El recorrido necesita al menos dos puntos": "The activity needs at least two points",
    "El recorrido es demasiado corto": "The activity is too short",
    "Manda el texto del fichero o un enlace": "Send the file contents or a link",
    "Formato no reconocido: admite GPX, KML, TCX o GeoJSON": "Unrecognised format: GPX, KML, TCX or GeoJSON are accepted",
    "El GeoJSON no es válido": "The GeoJSON is not valid",
    "El fichero no contiene un recorrido (hacen falta al menos dos puntos)": "The file has no track (at least two points are needed)",
    "El enlace debe empezar por http:// o https://": "The link must start with http:// or https://",
    "Ese enlace no apunta a una dirección pública": "That link does not point to a public address",
    "El fichero del enlace es demasiado grande (máximo 6 MB)": "The linked file is too large (6 MB maximum)",
    "El enlace redirige demasiadas veces": "The link redirects too many times",
    "El KMZ no contiene un KML": "The KMZ has no KML inside",
    "El KMZ está dañado": "The KMZ is damaged",
    "No existe ese aviso": "That notification does not exist",
    "Repetidor no encontrado": "Repeater not found",
    "Centro emisor no encontrado": "Transmitter site not found",
    "No existe ese favorito": "That favourite does not exist",
    "Has llegado al máximo de favoritos de radio": "You have reached the maximum number of radio favourites",
    "Tienes demasiadas propuestas pendientes de revisar": "You have too many proposals awaiting review",
    "No conozco ninguna radio con ese nombre": "I don't know any radio station with that name",
    "No existe esa propuesta": "That proposal does not exist",
    "Esa propuesta ya está revisada": "That proposal has already been reviewed",
    "Solo las cuentas de revisión pueden ver y resolver propuestas": "Only reviewer accounts can see and resolve proposals",
    "Aún no tienes radios favoritas": "You have no favourite stations yet",
    "Ese centro no emite en esa frecuencia": "That transmitter site does not broadcast on that frequency",
    "Indica el centro emisor o el punto (lat y lon)": "Give the transmitter site or the point (lat and lon)",
    "No hay ninguna emisora en esa frecuencia cerca de ese punto": "There is no station on that frequency near that point",
    "Esa emisora ya tiene nombre en los datos oficiales": "That station already has a name in the official data",
    "Indica la posición (lat/lon o localizador)": "Give the position (lat/lon or locator)",
    "Este repetidor no está en BrandMeister": "This repeater is not on BrandMeister",
    "BrandMeister no responde ahora": "BrandMeister is not responding right now",
    "Zona demasiado grande: acerca el mapa (máx. 6°)": "Area too large: zoom in on the map (max. 6°)",
    "La distancia tiene que estar entre 50 m y 200 km": "The distance must be between 50 m and 200 km",
    # conflictos y límites
    "Demasiados avisos pendientes": "Too many pending notifications",
    "La memoria está desactivada: actívala en Ajustes → Privacidad y memoria": "Memory is turned off: enable it in Settings → Privacy and memory",
    "Demasiadas comprobaciones; inténtalo más tarde": "Too many checks; try again later",
    "Demasiadas consultas; inténtalo más tarde": "Too many requests; try again later",
    # datos no válidos (422)
    "bbox: sur,oeste,norte,este": "bbox: south,west,north,east",
    "contenido_b64 no válido": "Invalid contenido_b64",
    "Ese paso ya ha empezado o queda demasiado lejos": "That pass has already started or is too far ahead",
    "Ese proveedor no usa clave propia": "That provider does not use your own key",
    "Formato: lat,lon;lat,lon": "Format: lat,lon;lat,lon",
    "Formato: lat,lon,nombre;lat,lon,nombre": "Format: lat,lon,name;lat,lon,name",
    "Hora no válida": "Invalid time",
    "Indica al menos 2 lugares": "Give at least 2 places",
    "Indica al menos dos puntos o una ruta guardada": "Give at least two points or a saved route",
    "Indica el principio y el final del silencio": "Give the start and end of the quiet hours",
    "Indica el usuario y la contraseña": "Enter the username and password",
    "Indica lat+lon o loc": "Give lat+lon or loc",
    "Indica place o lat+lon": "Give place or lat+lon",
    "La clave contiene espacios o comillas": "The key contains spaces or quotes",
    "La clave del logbook de QRZ tiene la forma XXXX-XXXX-XXXX-XXXX (QRZ → Logbook → Settings)":
        "The QRZ logbook key looks like XXXX-XXXX-XXXX-XXXX (QRZ → Logbook → Settings)",
    "La nota es demasiado corta": "The note is too short",
    "No guardo correos, teléfonos, enlaces ni números de documentos o cuentas":
        "I don't store emails, phone numbers, links or ID/account numbers",
    "No guardo datos de salud, creencias, ideología, origen, orientación sexual ni claves o documentos. Prueba con una preferencia de uso (actividades, lugares, unidades…).":
        "I don't store health data, beliefs, ideology, origin, sexual orientation, keys or documents. Try a usage preference instead (activities, places, units…).",
    "No se puede abrir el certificado .p12 (¿contraseña del certificado?)": "Cannot open the .p12 certificate (wrong certificate password?)",
    "Para subir a LoTW indica la estación: indicativo, entidad DXCC, locator, zona CQ y zona ITU (como en TQSL)":
        "To upload to LoTW, set up the station: callsign, DXCC entity, locator, CQ zone and ITU zone (as in TQSL)",
    "Proveedor desconocido": "Unknown provider",
    "Suscripción no válida": "Invalid subscription",
    "Variable no válida": "Invalid variable",
    "Zona horaria desconocida (p. ej. Europe/Madrid)": "Unknown time zone (e.g. Europe/Madrid)",
    # ValueError de los módulos que llegan como 422/413
    "El GPX no contiene una ruta o track válido": "The GPX file has no valid route or track",
    "Modo no soportado (foot|car)": "Unsupported mode (foot|car)",
    "Indica al menos origen y destino, o un GPX": "Give at least a start and an end, or a GPX file",
    "La ruta es demasiado corta": "The route is too short",
    "La travesía es demasiado corta": "The trip is too short",
    "Ajustes demasiado grandes": "Settings too large",
    "Indicativo no válido": "Invalid callsign",
    "Fecha/hora no válida": "Invalid date/time",
    "Locator no válido (p. ej. IN80 o IN80do)": "Invalid locator (e.g. IN80 or IN80do)",
    "Locator inválido": "Invalid locator",
    "ADIF demasiado grande (máx. 3 MB)": "ADIF file too large (max. 3 MB)",
    # servicios externos (502/503)
    "Fuente de calidad del aire no disponible": "Air quality source unavailable",
    "Fuente de datos no disponible": "Data source unavailable",
    "Fuente de modelos no disponible": "Weather model source unavailable",
    "Fuente de datos no disponible ahora": "Data source unavailable right now",
    "La IA que tienes configurada no puede ver fotos; elige Mistral (servidor o tu clave), OpenAI, Anthropic u OpenRouter con tu clave":
        "Your configured AI cannot see photos; choose Mistral (server or your key), OpenAI, Anthropic or OpenRouter with your key",
    "La foto debe ser JPEG, PNG o WebP": "The photo must be JPEG, PNG or WebP", "La foto pesa demasiado (máx. 2 MB)": "The photo is too large (max. 2 MB)",
    "Fuente de oleaje no disponible": "Wave data source unavailable",
    "La IA no ha respondido": "The AI did not respond",
    "Base de datos no disponible": "Database unavailable",
    "El servidor no puede guardar claves (falta MG_SECRET_KEY)": "The server cannot store keys (MG_SECRET_KEY is missing)",
    "El servidor no puede guardar credenciales (falta MG_SECRET_KEY)": "The server cannot store credentials (MG_SECRET_KEY is missing)",
    "El servidor no tiene IA configurada; añade tu propia clave en Ajustes": "The server has no AI configured; add your own key in Settings",
    "Las alertas no están activas en este servidor": "Alerts are not enabled on this server",
    "Las notificaciones no están configuradas en este servidor": "Notifications are not configured on this server",
    "No hay datos orbitales (TLE) disponibles ahora": "No orbital data (TLE) available right now",
    "Sin clave del servidor no se pueden firmar enlaces": "Links cannot be signed without the server key",
    # IA: ai.friendly_error y ai.why_failed
    "La clave de API no es válida o ha caducado": "The API key is invalid or has expired",
    "Sin saldo en la cuenta del proveedor": "No credit left on the provider account",
    "El proveedor ha rechazado la petición (permisos de la clave)": "The provider rejected the request (key permissions)",
    "Ese modelo no existe en el proveedor": "That model does not exist at the provider",
    "El proveedor limita el uso ahora mismo; prueba en unos minutos": "The provider is rate-limiting right now; try again in a few minutes",
    "El proveedor tardó demasiado en responder": "The provider took too long to respond",
    "No se pudo contactar con el proveedor": "Could not reach the provider",
    "La IA no ha podido responder ahora.": "The AI could not answer right now.",
    "Los modelos gratuitos están saturados ahora mismo (límite de uso de OpenRouter).": "The free models are overloaded right now (OpenRouter usage limit).",
    "La IA respondió con cifras que no estaban en los datos y se descartó por seguridad.":
        "The AI answered with figures that were not in the data, so it was discarded for safety.",
    "Los modelos gratuitos no han devuelto una respuesta válida.": "The free models did not return a valid answer.",
    "Falta el modelo": "Model missing",
    "Respuesta vacía del modelo": "Empty answer from the model",
}



# nombres (en minúsculas) de reglas.VARIABLES y alertas.VARIABLES_METEO, tal como salen en «El umbral de …»
VARIABLES_EN = {"viento": "wind", "rachas": "gust", "lluvia en 24 h": "24 h rain", "oleaje": "wave height", "aviso oficial": "official warning",
                "helada": "frost", "calor": "heat", "nieve en 24 h": "24 h snow"}
UNIDADES_EN = {"nivel": "level"}


def _rec(s: str) -> str:
    """Traduce una parte (p. ej. el motivo tras «:») si se conoce; si no, la deja."""
    return traducir(s)


PATRONES: list[tuple[re.Pattern, Callable[[re.Match], str]]] = [
    (re.compile(r"^Máximo (\d+) alertas; borra alguna antes$"), lambda m: f"Maximum {m[1]} alerts; delete one first"),
    (re.compile(r"^Máximo (\d+) dispositivos; desactiva alguno antes$"), lambda m: f"Maximum {m[1]} devices; turn one off first"),
    (re.compile(r"^Máximo (\d+) avisos personalizados por dispositivo; borra alguno antes$"),
     lambda m: f"Maximum {m[1]} custom notifications per device; delete one first"),
    (re.compile(r"^Máximo (\d+) alertas de ruta \(cada una consulta varios puntos\)$"),
     lambda m: f"Maximum {m[1]} route alerts (each one checks several points)"),
    (re.compile(r"^Máximo (\d+) rutas guardadas; borra alguna antes$"), lambda m: f"Maximum {m[1]} saved routes; delete one first"),
    (re.compile(r"^Máximo (\d+) recorridos; borra alguno antes$"), lambda m: f"Maximum {m[1]} recorded activities; delete one first"),
    (re.compile(r"^El fichero no es un (GPX|KML|TCX) válido$"), lambda m: f"The file is not a valid {m[1]}"),
    (re.compile(r"^El enlace respondió con un error (\d+)$"), lambda m: f"The link returned error {m[1]}"),
    (re.compile(r"^(.+) solo deja descargar el recorrido con tu sesión: .*$", re.S),
     lambda m: f"{m[1]} only lets you download the track while signed in: download the GPX or KML there and open it with Meteo Guilda (or share it with the app)"),
    (re.compile(r"^Máximo (\d+) contactos por cuaderno$"), lambda m: f"Maximum {m[1]} QSOs per logbook"),
    (re.compile(r"^Máximo (\d+) caracteres$"), lambda m: f"Maximum {m[1]} characters"),
    (re.compile(r"^Ya hay (\d+) notas; borra alguna para añadir otra$"), lambda m: f"There are already {m[1]} notes; delete one to add another"),
    (re.compile(r"^(.+) no está conectado: añade tus credenciales en la web \(Radio → Cuaderno → Servicios\)$"),
     lambda m: f"{m[1]} is not connected: add your credentials in the web app (Radio → Logbook → Services)"),
    (re.compile(r"^(.+) no responde: (.*)$", re.S), lambda m: f"{m[1]} is not responding: {m[2]}"),
    (re.compile(r"^El fichero pesa más de (\d+) MB$"), lambda m: f"The file is larger than {m[1]} MB"),
    (re.compile(r"^El umbral de (.+) debe estar entre (\S+) y (\S+) ?(.*)$"),
     lambda m: f"The {VARIABLES_EN.get(m[1], m[1])} threshold must be between {m[2]} and {m[3]}{(' ' + UNIDADES_EN.get(m[4], m[4])) if m[4] else ''}"),
    (re.compile(r"^Banda no válida: (.*)$"), lambda m: f"Invalid band: {m[1]}"),
    (re.compile(r"^Falta la potencia \(W\) y las horas al día de «(.+)»$"), lambda m: f"Missing the power (W) and hours a day of «{m[1]}»"),
    (re.compile(r"^Indica cuántas horas al día usas «(.+)» \(o los kWh por uso\)$"),
     lambda m: f"Say how many hours a day you use «{m[1]}» (or the kWh per use)"),
    (re.compile(r"^Máximo (\d+) salidas en el diario; borra alguna antes$"), lambda m: f"Maximum {m[1]} outings in the journal; delete one first"),
    (re.compile(r"^Máximo (\d+) partes al día$"), lambda m: f"Maximum {m[1]} trip briefings a day"),
    (re.compile(r"^Máximo (\d+) observaciones al día$"), lambda m: f"Maximum {m[1]} observations a day"),
    (re.compile(r"^No se pudo calcular el parte: (.*)$", re.S), lambda m: f"Could not compute the trip briefing: {m[1]}"),
    (re.compile(r"^El fichero no es un GPX válido(.*)$", re.S), lambda m: f"The file is not a valid GPX{m[1]}"),
    (re.compile(r"^Parámetro «(.+)» no válido: (.*)$", re.S), lambda m: f"Invalid parameter «{m[1]}»: {m[2]}"),
    (re.compile(r"^Has llegado al límite de (\d+) consultas al día con la IA del servidor\. Vuelve mañana o añade tu propia clave de IA en Ajustes\.$"),
     lambda m: f"You have reached the limit of {m[1]} requests a day with the server AI. Come back tomorrow or add your own AI key in Settings."),
    (re.compile(r"^Has llegado al límite de (\d+) fotos al día con la IA del servidor\. Vuelve mañana o añade tu propia clave de IA en Ajustes\.$"),
     lambda m: f"You have reached the limit of {m[1]} photos a day with the server AI. Come back tomorrow or add your own AI key in Settings."),
    (re.compile(r"^Máximo (\d+) actividades; borra alguna antes$"), lambda m: f"Maximum {m[1]} activities; delete one first"),
    (re.compile(r"^Actividad de mar no válida\. Opciones: (.*)$"), lambda m: f"Invalid sea activity. Options: {m[1]}"),
    (re.compile(r"^Plantilla desconocida\. Opciones: (.*)$"), lambda m: f"Unknown template. Options: {m[1]}"),
    (re.compile(r"^Actividad desconocida\. Opciones: (.*)$"), lambda m: f"Unknown activity. Options: {m[1]}"),
    (re.compile(r"^Ya se verifican (\d+) lugares extra en este servidor \(es el tope para no gastar la cuota de Open-Meteo\)$"),
     lambda m: f"{m[1]} extra places are already verified on this server (the cap that protects the Open-Meteo quota)"),
    (re.compile(r"^El proveedor respondió con el error (\d+)$"), lambda m: f"The provider answered with error {m[1]}"),
    # con un motivo técnico detrás (el motivo se deja tal cual si no se conoce)
    (re.compile(r"^La IA no ha respondido: (.*)$", re.S), lambda m: f"The AI did not respond: {_rec(m[1])}"),
    (re.compile(r"^Fuente de modelos no disponible: (.*)$", re.S), lambda m: f"Weather model source unavailable: {m[1]}"),
    (re.compile(r"^Buscador no disponible: (.*)$", re.S), lambda m: f"Place search unavailable: {m[1]}"),
    (re.compile(r"^No se pudo calcular la ruta: (.*)$", re.S), lambda m: f"Could not compute the route: {_rec(m[1])}"),
    (re.compile(r"^No se pudo calcular la salida: (.*)$", re.S), lambda m: f"Could not compute the trip: {_rec(m[1])}"),
    (re.compile(r"^Servicio de elevaciones no disponible: (.*)$", re.S), lambda m: f"Elevation service unavailable: {m[1]}"),
]


def traducir(detail: str) -> str:
    """El mensaje en inglés si se conoce; si no, el original."""
    if not isinstance(detail, str):
        return detail
    if detail in EXACTO:
        return EXACTO[detail]
    for p, f in PATRONES:
        m = p.match(detail)
        if m:
            return f(m)
    return detail


def para(request, detail: str) -> str:
    """`detail` en el idioma de la interfaz de la petición (para las respuestas que no pasan por el manejador de HTTPException)."""
    from . import textos_en
    return traducir(detail) if textos_en.idioma(request.headers.get("accept-language"), request.query_params.get("idioma")) == "en" else detail
