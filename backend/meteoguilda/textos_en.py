"""Inglés de los textos que redacta el backend con REGLAS (motivos y niveles de riesgo, equipo, notas y métodos).

La lógica se queda en español y no cambia: rutas, salidas y verificación calculan igual y las reglas siguen comparando textos en español
(p. ej. «Niebla» o «Cota de nieve» en `salidas._equipo`). Solo al final, si la interfaz está en inglés, `traducir` devuelve una COPIA de la
respuesta con esos textos en inglés. Así el nivel (verde/ámbar/rojo) nunca depende del idioma.

- Idioma: parámetro `idioma` explícito o, si no, la cabecera `Accept-Language` que envía el front (siempre «es» o «en», el idioma de la
  interfaz, no el del navegador). Sin nada de eso (MCP, curl), español.
- Solo se tocan las claves de `CLAVES` y solo si el texto coincide entero con el diccionario o con un patrón: lo desconocido queda igual.
"""
from __future__ import annotations

import re
from typing import Any

CLAVES = {"motivos", "texto", "nivel_texto", "equipo", "nota", "motivo", "tramos_criticos", "metodo", "frase"}

EXACTO: dict[str, str] = {
    # niveles (routing.LEVEL_TXT, salidas.TEXTO)
    "Favorable": "Favourable", "Precaución": "Caution", "Desaconsejable": "Not advisable",
    "Sin datos para esa hora (máx. 72 h)": "No data for that time (max. 72 h)",
    "La hora de salida queda fuera de los datos (máx. 72 h)": "The departure time is outside the data (max. 72 h)",
    # motivos (routing.risk y salidas.reglas_extra / _nivel_mar)
    "Posible hielo o nieve en el suelo": "Possible ice or snow on the ground", "Riesgo de tormentas": "Risk of thunderstorms", "Tramo de noche": "Night-time stretch",
    "Niebla probable en cotas altas (orientación difícil)": "Fog likely at altitude (hard navigation)",
    "Tormentas posibles por la tarde: termina antes o ten plan de escape": "Afternoon thunderstorms possible: finish earlier or have an escape plan",
    "Posible hielo o escarcha en el asfalto": "Possible ice or frost on the road", "Niebla probable: reduce la velocidad": "Fog likely: slow down",
    "De noche y con precipitación": "At night and with precipitation",
    "Riesgo de tormenta": "Risk of thunderstorm", "Chubascos fuertes (visibilidad)": "Heavy showers (visibility)", "Navegación de noche": "Sailing at night",
    # equipo (salidas._equipo)
    "Chaleco salvavidas para cada persona": "A life jacket for everyone on board",
    "Emisora VHF marina (canal 16) y teléfono en funda estanca": "Marine VHF radio (channel 16) and phone in a waterproof case",
    "Parte costero de AEMET antes de salir": "Check AEMET's coastal forecast before leaving", "Ropa de agua": "Waterproofs",
    "Rizos o vela de capa preparados (viento de 20 nudos o más)": "Reefs or storm sail ready (winds of 20 knots or more)",
    "Luces de navegación y linterna": "Navigation lights and a torch", "Agua de sobra, gorra y crema solar": "Plenty of water, a cap and sunscreen",
    "Cadenas o neumáticos de invierno, rascador y manta": "Snow chains or winter tyres, an ice scraper and a blanket",
    "Antinieblas revisadas y más distancia de seguridad": "Fog lights checked and a longer safety distance",
    "Evita remolques o cargas altas en la baca": "Avoid trailers or tall loads on the roof rack", "Depósito lleno y teléfono cargado": "Full tank and charged phone",
    "Agua y algo de comida": "Water and some food", "Mapa o track sin conexión y batería de repuesto": "Offline map or track and a spare battery",
    "Botiquín y manta térmica": "First-aid kit and emergency blanket", "Chubasquero y funda para la mochila": "Rain jacket and backpack cover",
    "Cortavientos y capa de abrigo": "Windproof jacket and a warm layer", "Crampones o microcrampones, guantes y gorro": "Crampons or microspikes, gloves and a hat",
    "Un litro de agua más, gorra y crema solar": "An extra litre of water, a cap and sunscreen", "Frontal con pilas de repuesto": "Headlamp with spare batteries",
    "Plan de retirada antes de las 14 h y aléjate de crestas si truena": "Plan to turn back before 2 pm and keep off ridges if it thunders",
    "Emisora de 2 m/70 cm y baliza APRS si la tienes": "2 m/70 cm radio and an APRS beacon if you have one",
    # notas
    "Semáforo por reglas (no IA) sobre la media de modelos a la hora de paso. No sustituye a los avisos oficiales ni a tu criterio.":
        "Traffic light by rules (not AI) on the model mean at the time you pass. It doesn't replace official warnings or your own judgement.",
    "Tramos en línea recta a velocidad constante; oleaje del modelo marino (malla de 5-25 km: cerca de la costa puede diferir). Semáforo por reglas (no IA). "
    "No sustituye al parte de AEMET ni de Salvamento Marítimo.":
        "Straight-line legs at constant speed; waves from the marine model (5-25 km grid: it may differ near the coast). Traffic light by rules (not AI). "
        "It doesn't replace the AEMET or Spanish Maritime Rescue forecasts.",
    "Las estaciones reales coinciden con los modelos.": "Real stations agree with the models.",
    "Las estaciones reales se desvían algo de los modelos: fíate algo menos de las primeras horas.":
        "Real stations deviate somewhat from the models: trust the first hours a little less.",
    "Las estaciones reales se desvían claramente de los modelos: manda lo observado en las próximas horas.":
        "Real stations clearly deviate from the models: go by the observations for the next few hours.",
    "Error medio de la temperatura prevista a 24 h frente a la medida por estaciones oficiales de altitud parecida (AEMET, XEMA y METAR) a ≤ 25 km, llevada a la altitud del lugar.":
        "Mean error of the temperature forecast 24 h ahead against official stations at a similar altitude (AEMET, XEMA and METAR) within 25 km, adjusted to the place's altitude.",
    "Se consulta cada lugar una vez cada 6 h (a las 00, 06, 12 y 18 UTC) y solo si Open-Meteo va holgado; hacen falta estaciones oficiales de altitud parecida a ≤ 40 km.":
        "Each place is checked once every 6 h (at 00, 06, 12 and 18 UTC) and only if Open-Meteo has spare quota; official stations at a similar altitude within 40 km are needed.",
}

DOUGLAS = {"calma": "calm", "rizada": "smooth", "marejadilla": "slight", "marejada": "moderate", "fuerte marejada": "rough", "gruesa": "very rough",
           "muy gruesa": "high", "arbolada": "very high", "montañosa": "phenomenal"}
N = r"(−?-?[\d.,]+)"

PATRONES: list[tuple[re.Pattern, Any]] = [(re.compile(p), r) for p, r in [
    (rf"^Rachas de {N} km/h$", r"Gusts of \1 km/h"),
    (rf"^Rachas de {N} km/h: viento lateral \(furgonetas, caravanas, motos\)$", r"Gusts of \1 km/h: crosswind (vans, caravans, motorbikes)"),
    (rf"^Viento sostenido de {N} km/h$", r"Sustained wind of \1 km/h"),
    (rf"^Lluvia fuerte \({N} mm/h\)$", r"Heavy rain (\1 mm/h)"), (rf"^Lluvia \({N} mm/h\)$", r"Rain (\1 mm/h)"),
    (rf"^Nevada intensa \({N} cm/h\)$", r"Heavy snowfall (\1 cm/h)"), (rf"^Nieve \({N} cm/h\)$", r"Snow (\1 cm/h)"),
    (rf"^Calor extremo \({N} °C\)$", r"Extreme heat (\1 °C)"), (rf"^Calor \({N} °C\)$", r"Heat (\1 °C)"),
    (rf"^Frío extremo \({N} °C\)$", r"Extreme cold (\1 °C)"), (rf"^Frío \({N} °C\)$", r"Cold (\1 °C)"),
    (rf"^Cota de nieve \({N} m\) en la altitud del tramo \({N} m\) con precipitación$", r"Snow level (\1 m) at the stretch's altitude (\2 m) with precipitation"),
    (rf"^Isocero \({N} m\) por debajo del tramo: suelo helado probable$", r"Freezing level (\1 m) below the stretch: icy ground likely"),
    (rf"^Sensación térmica de {N} °C$", r"Wind chill of \1 °C"),
    (rf"^Oleaje de {N} m \(([^)]+)\)$", lambda m: f"Waves of {m[1]} m ({DOUGLAS.get(m[2], m[2])})"),
    (rf"^Viento de {N} nudos \(fuerza 6 o más\)$", r"Wind of \1 knots (force 6 or more)"), (rf"^Viento de {N} nudos$", r"Wind of \1 knots"),
    (rf"^Rachas de {N} nudos$", r"Gusts of \1 knots"),
    (rf"^Radio de 2 m/70 cm: {N} repetidores cubren parte del recorrido$", r"2 m/70 cm radio: \1 repeaters cover part of the route"),
    (rf"^Emisora de 2 m/70 cm \({N} repetidores cubren parte del recorrido\) y baliza APRS si la tienes$",
     r"2 m/70 cm radio (\1 repeaters cover part of the route) and an APRS beacon if you have one"),
    (rf"^Aún no hay {N} comparaciones por modelo este mes \(hacen falta estaciones oficiales de altitud parecida a ≤ {N} km\)\.$",
     r"Not yet \1 comparisons per model this month (official stations at a similar altitude within \2 km are needed)."),
    (rf"^Temperatura prevista por cada modelo a 12 y 24 h, comparada con la mediana de las estaciones oficiales de altitud parecida \(AEMET, XEMA y METAR\) a ≤ {N} km, llevada a la altitud del lugar\. "
     rf"MAE = error medio sin signo; sesgo > 0 = el modelo se pasa de caliente\. Mínimo {N} comparaciones por modelo\.$",
     r"Each model's temperature forecast 12 and 24 h ahead, compared with the median of official stations at a similar altitude (AEMET, XEMA and METAR) within \1 km, adjusted to the place's altitude. "
     r"MAE = mean unsigned error; bias > 0 = the model runs too warm. At least \2 comparisons per model."),
    (rf"^Previsión de cada modelo a {N} h vista frente a la mediana de lo medido a ≤ {N} km: estaciones oficiales de altitud parecida \(AEMET, XEMA y METAR; "
     r"la lluvia, AEMET y XEMA\) y balizas APRS con control de calidad, con la temperatura llevada a la altitud del lugar\. MAE = error medio sin signo; sesgo > 0 = el modelo prevé de más\. "
     rf"Viento medio a 10 m en m/s; lluvia en mm en la hora \(acierto = llueve o no, umbral {N} mm\)\. "
     rf"Mínimo {N} comparaciones por modelo y ventana\. Las balizas APRS suelen estar a menos altura o más resguardadas: su sesgo de viento es esperable\.$",
     r"Each model's forecast \1 h ahead against the median of what was measured within \2 km: official stations at a similar altitude (AEMET, XEMA and METAR; "
     r"rain AEMET and XEMA) and quality-checked APRS beacons, with temperature adjusted to the place's altitude. MAE = mean unsigned error; bias > 0 = the model forecasts too high. "
     r"Mean wind at 10 m in m/s; rain in mm per hour (hit = rain or no rain, \3 mm threshold). "
     r"At least \4 comparisons per model and window. APRS beacons are usually lower or more sheltered: their wind bias is expected."),
]]
# dic-2026: postproceso, conjuntos, «Ahora» y Brier
EXACTO.update({
    "Conjuntos de ECMWF, DWD ICON y NOAA GEFS: cada centro lanza su modelo decenas de veces con condiciones de partida algo distintas. "
    "Probabilidad = proporción de miembros que lo cumplen (cada centro pesa igual). P10 y P90: 8 de cada 10 escenarios quedan entre esos valores.":
        "ECMWF, DWD ICON and NOAA GEFS ensembles: each centre runs its model dozens of times from slightly different starting conditions. "
        "Probability = share of members that meet the condition (each centre weighs the same). P10 and P90: 8 in 10 scenarios fall between them.",
    "Conjuntos de ECMWF, DWD ICON y NOAA GEFS: cada centro lanza su modelo decenas de veces con condiciones de partida algo distintas. "
    "Probabilidad = proporción de miembros que lo cumplen (cada centro pesa igual). P10 y P90: 8 de cada 10 escenarios quedan entre esos valores. "
    "Temperatura corregida del sesgo local de cada centro.":
        "ECMWF, DWD ICON and NOAA GEFS ensembles: each centre runs its model dozens of times from slightly different starting conditions. "
        "Probability = share of members that meet the condition (each centre weighs the same). P10 and P90: 8 in 10 scenarios fall between them. "
        "Temperature corrected for each centre's local bias.",
    "Lluvia cada 15 min de los modelos de alta resolución (ICON-D2, AROME) vía Open-Meteo, contrastada con lo medido en la última hora por las "
    "estaciones oficiales a ≤ 15 km.":
        "Rain every 15 min from high-resolution models (ICON-D2, AROME) via Open-Meteo, checked against what official stations within 15 km "
        "measured in the last hour.",
    "Lluvia cada 15 min de los modelos de alta resolución (ICON-D2, AROME) vía Open-Meteo, contrastada con lo medido en la última hora por las "
    "estaciones oficiales a ≤ 15 km. Temperatura y humedad de ahora: el modelo más la diferencia que tenía con las estaciones oficiales "
    "cercanas a la hora de su última lectura (llevada a la altitud del punto).":
        "Rain every 15 min from high-resolution models (ICON-D2, AROME) via Open-Meteo, checked against what official stations within 15 km "
        "measured in the last hour. Current temperature and humidity: the model plus the difference it had with nearby official stations at "
        "the time of their latest reading (brought to the altitude of the point).",
    "Del modelo (no hay estaciones oficiales cerca a altitud parecida).": "From the model (no official stations nearby at a similar altitude).",
    "Probabilidad de lluvia (≥ 0,2 mm en la hora) de los conjuntos frente a las estaciones oficiales. Brier: 0 es perfecto; BSS > 0 = mejor que "
    "decir siempre la frecuencia observada del periodo.":
        "Ensemble rain probability (≥ 0.2 mm in the hour) against official stations. Brier: 0 is perfect; BSS > 0 = better than always "
        "forecasting the observed frequency of the period.",
    "Sin lluvia en las próximas 3 horas.": "No rain in the next 3 hours.",
    "Llueve ahora según las estaciones cercanas, pero los modelos no la ven seguir: debería parar pronto.":
        "Nearby stations report rain now, but the models don't see it continuing: it should stop soon.",
})
INTENSIDAD = {"débil": "light", "moderada": "moderate", "fuerte": "heavy", "muy fuerte": "very heavy"}
PATRONES += [(re.compile(p), r) for p, r in [
    (rf"^Corrección del sesgo de cada modelo según la hora del día, aprendida de sus últimos {N} días frente a estaciones de altitud parecida "
     r"\(lo reciente pesa más; con pocas comparaciones se corrige menos\)\. La media pondera cada modelo por lo poco que se equivoca una vez corregido\.$",
     r"Each model's bias is corrected by time of day, learnt from its last \1 days against stations at a similar altitude (recent data weighs more; "
     r"with few comparisons it corrects less). The average weights each model by how little it errs once corrected."),
    (rf"^Corrección en pausa: en los últimos {N} días la previsión corregida \({N} °C de error medio\) ha acertado menos que la media simple "
     rf"de los modelos \({N} °C\)\. Se reactiva sola cuando deja de ser así\.$",
     r"Correction paused: over the last \1 days the corrected forecast (\2 °C mean error) did worse than the plain average of the models "
     r"(\3 °C). It resumes by itself when that stops being the case."),
    (rf"^Ajustada a lo que mide (.+?) \({N} km\)(?:: el modelo daba {N} °C)?\.$",
     lambda m: f"Adjusted to what {m[1]} ({m[2]} km) measures" + (f": the model said {m[3]} °C." if m[3] else ".")),
    (rf"^Ajustada a lo que miden {N} estaciones cercanas \(la más próxima, (.+?), a {N} km\)(?:: el modelo daba {N} °C)?\.$",
     lambda m: f"Adjusted to what {m[1]} nearby stations measure (closest, {m[2]}, {m[3]} km away)" + (f": the model said {m[4]} °C." if m[4] else ".")),
    (r"^Llueve \(([^)]+)\) y debería parar hacia las (\d\d:\d\d)\.$", lambda m: f"Raining ({INTENSIDAD.get(m[1], m[1])}); it should stop around {m[2]}."),
    (rf"^Lluvia ([a-zé ]+?) durante las próximas 3 h \(≈ {N} mm\)\.$", lambda m: f"{INTENSIDAD.get(m[1], m[1]).capitalize()} rain for the next 3 h (≈ {m[2]} mm)."),
    (rf"^Lluvia ([a-zé ]+?) (?:a partir de las (\d\d:\d\d)|ya)(?:, hasta las (\d\d:\d\d))? \(≈ {N} mm en 3 h\)\.$",
     lambda m: f"{INTENSIDAD.get(m[1], m[1]).capitalize()} rain " + (f"from {m[2]}" if m[2] else "now") + (f" until {m[3]}" if m[3] else "")
     + f" (≈ {m[4]} mm in 3 h)."),
]]
_KM = re.compile(r"^km ([^:]+): (.+)$")


def idioma(accept_language: str | None, explicito: str | None = None) -> str:
    """«en» si se pide inglés (parámetro explícito o primer idioma de Accept-Language); si no, «es»."""
    if explicito in ("es", "en"):
        return explicito
    primero = (accept_language or "").split(",")[0].split(";")[0].strip().lower()
    return "en" if primero.split("-")[0] == "en" else "es"


def frase(s: str) -> str | None:
    """Traducción de un texto completo, o None si no se conoce."""
    if s in EXACTO:
        return EXACTO[s]
    for p, r in PATRONES:
        m = p.match(s)
        if m:
            return r(m) if callable(r) else m.expand(r)
    return None


def _texto(s: str) -> str:
    t = frase(s)
    if t is not None:
        return t
    m = _KM.match(s)                      # tramos_criticos: «km 2–5: motivo, motivo» (los motivos pueden llevar comas dentro)
    if m:
        trozos, out, i = m[2].split(", "), [], 0
        while i < len(trozos):
            for j in range(len(trozos), i, -1):
                t = frase(", ".join(trozos[i:j]))
                if t is not None:
                    out.append(t)
                    i = j
                    break
            else:
                out.append(trozos[i])
                i += 1
        return f"km {m[1]}: {', '.join(out)}"
    return s


def _valor(v: Any) -> Any:
    if isinstance(v, str):
        return _texto(v)
    if isinstance(v, list):
        return [_valor(x) for x in v]
    return traducir(v, "en")


def traducir(obj: Any, lang: str) -> Any:
    """Copia de `obj` con los textos de reglas en inglés si `lang` == «en» (no modifica el original: puede venir de una caché)."""
    if lang != "en":
        return obj
    if isinstance(obj, dict):
        return {k: (_valor(v) if k in CLAVES else traducir(v, lang)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [traducir(x, lang) for x in obj]
    return obj
