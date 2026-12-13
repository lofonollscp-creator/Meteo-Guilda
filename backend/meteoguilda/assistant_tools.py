"""Herramientas del asistente de IA: lo mismo que se hace a mano en la app (buscar un pueblo, previsión, mar, aire, rutas, repetidores,
satélites…) pero pedido por chat. Cada herramienta llama a la API propia (misma validación, cachés y límites que la web y el MCP).

Funciona con cualquier modelo, sin depender de «function calling»: el modelo escribe una línea
    <tool>{"name":"prevision","args":{"lugar":"Sitges"}}</tool>
el servidor la ejecuta y le devuelve el resultado, hasta MAX_PASOS vueltas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from . import ai, alertas, geocode

log = logging.getLogger("meteoguilda.asistente")

MAX_PASOS = 6          # vueltas modelo -> herramientas -> modelo
MAX_LLAMADAS = 4       # herramientas por vuelta
MAX_CHARS = 3200       # resultado devuelto al modelo por herramienta

# nombre -> (descripción para el modelo, argumentos). «lugar» = nombre de pueblo/ciudad, «aquí» o «mi ubicación».
CATALOGO: dict[str, tuple[str, str]] = {
    "buscar_lugar": ("Busca pueblos, ciudades o parajes por nombre y devuelve coordenadas.", "consulta"),
    "prevision": ("Previsión de modelos (hasta 5 días, medias y confianza) de un lugar, y en `ahora_mismo` el tiempo de este momento con la "
                  "temperatura ajustada a lo que miden las estaciones oficiales cercanas: úsalo para «¿qué temperatura hace?».", "lugar"),
    "avisos": ("Avisos oficiales vigentes (AEMET) en un lugar.", "lugar"),
    "prediccion_oficial": ("Predicción oficial: del Meteocat a 8 días en Cataluña y, fuera (o si no hay), la de AEMET del municipio a 7 días comparada con la de Guilda. "
                           "Úsala para contrastar con los modelos, no en cada respuesta: las cuotas son limitadas.", "lugar"),
    "aire": ("Calidad del aire, UV y polen.", "lugar"),
    "mar": ("Estado del mar: oleaje, periodo, agua (costa).", "lugar"),
    "comparar": ("Compara 2-4 lugares (cifras de 48 h y veredicto).", "lugares (lista de nombres)"),
    "actividad": ("Mejores ventanas para senderismo, ciclismo, dron, colada, estrellas o playa.", "actividad, lugar"),
    "ruta": ("Ruta a pie o en coche entre lugares con la meteo a la hora de paso y nivel de riesgo. Con ruta_guardada usa una ruta suya (también las importadas de GPX).",
             "desde, hasta, modo (foot|car), vias (lista opcional), ruta_guardada (nombre, en vez de desde/hasta), salida (ISO opcional)"),
    "observaciones": ("Observaciones reales cercanas: estaciones (APRS, METAR, XEMA) y lo que han enviado personas en las últimas horas (lluvia, granizo, niebla…).", "lugar, km"),
    "tiempo_evento": ("El tiempo en un lugar a una hora concreta de los próximos 5 días, con consejos (paraguas, abrigo) y avisos: para una cita, cena, "
                      "partido o viaje («¿necesito paraguas para la cena del jueves a las 21?»). Calcula tú la fecha y hora en ISO a partir de la fecha de hoy.",
                      "lugar, hora (ISO 8601, p. ej. 2026-12-10T21:00)"),
    "mejor_momento": ("¿Cuándo hago X? Franjas de los próximos 5 días en que se cumplen TODOS los límites de una actividad: las suyas guardadas (con sus "
                      "límites, franja y días) o una plantilla (senderismo, ciclismo, dron, colada, estrellas, playa) o límites que diga ahora. Sin actividad, "
                      "la próxima franja buena de cada una de las suyas. Con accion=guardar, guarda la actividad en su cuenta (y avisar=sí la avisa cuando se abra una franja).",
                      "actividad, lugar, accion (consultar|guardar), temp_min, temp_max, viento_max, racha_max (km/h), lluvia_max (mm/3 h), "
                      "prob_lluvia_max (%), desde, hasta (horas), dias (lista 0=lunes…6=domingo), duracion_h, avisar"),
    "parte_mar": ("Parte de mar y playa para una actividad (baño, kayak, paddle, vela, surf, pesca) en 48 h: si está bien, con precaución o "
                  "desaconsejado y por qué (olas, viento, rachas, TERRAL que aleja de la orilla, tormenta, agua fría), bandera orientativa de baño, "
                  "temperatura del agua, mareas y mejores franjas de día. Recuerda que manda la bandera del socorrista.", "lugar, actividad"),
    "clima": ("¿Es normal este tiempo? Compara con el clima 1991-2020 del lugar: hoy y próximos días frente a lo normal (y récords), cómo va el mes "
              "y los últimos 30 días (temperatura y % de lluvia normal), días seguidos sin llover y lluvia del año. Con fecha (AAAA-MM-DD o MM-DD), "
              "las normales y récords de ese día del calendario.", "lugar, fecha (opcional)"),
    "reportar": ("Propone enviar una observación de lo que la persona ve AHORA donde está (ella confirma con un botón): tipo despejado|nubes|llovizna|lluvia|"
                 "chubasco|nieve|aguanieve|granizo|niebla|tormenta|viento|helada|calima, intensidad 1-3 y texto corto. Solo si dice lo que está viendo.",
                 "tipo, intensidad, texto, lugar (por defecto aquí)"),
    "activacion": ("Modo activación SOTA/POTA: para una cumbre o parque (referencia como EA3/BC-001 o ES-0140, o nombre/lugar) da el mejor tramo de 48 h "
                   "(HF, VHF, satélites y tiempo para la antena), temperatura en la cumbre, repetidores, reglas y material. Con buscar=sí, lista las cumbres "
                   "y parques cercanos.", "ref, lugar, programa (sota|pota|todos), buscar (sí/no)"),
    "propagacion": ("Previsión de propagación troposférica VHF/UHF (gradiente de refractividad, 72 h) en un lugar.", "lugar"),
    "montana": ("Parte de montaña EN LA CUMBRE (a su altitud): temperatura y sensación, isoterma de 0 °C y cota de nieve, nieve nueva, viento y rachas "
                "en cresta, nivel por hora y mejores franjas de día en 72 h, y peligro de aludes (boletín de AEMET en el Pirineo). Si sabes la altitud de la "
                "cumbre, pásala.", "lugar (cumbre o refugio), altitud (m, opcional)"),
    "energia": ("¿Cuándo pongo la lavadora / cargo el coche? Mejores horas en 36 h para gastar X kWh en N horas seguidas: coste con el precio "
                "horario de la luz (PVPC, solo España) y lo que cubren sus placas solares (las guardadas en su cuenta o kwp, inclinacion, orientacion "
                "que diga ahora; 180 = sur). Con accion=guardar, guarda sus placas.",
                "lugar, consumo_kwh (lavadora ≈ 1,5; coche ≈ 15), duracion_h, kwp, inclinacion, orientacion, accion (consultar|guardar)"),
    "precio_luz": ("Precio de la luz (PVPC, España) hora a hora desde ahora: el de ahora y si es barata, media o cara, las horas y tramos más baratos "
                   "y caros y los mejores bloques de 1–4 h para poner algo.", ""),
    "historico_luz": ("HISTÓRICO DEL PRECIO DE LA LUZ (PVPC): últimos días hora a hora, media de cada día, las horas que suelen ser más baratas y caras, "
                      "y si hoy y mañana están por encima o por debajo de la media («¿hoy la luz está cara?», «¿a qué hora suele ser más barata?»).", "dias (1-30, 7)"),
    "consumo_luz": ("CALCULADORA DE CONSUMO: cuánto gastan (kWh/día y /mes) y cuestan (€/mes con el PVPC o su precio fijo) los aparatos que tiene "
                    "enchufados, qué gasta más y cuándo poner lo que se puede mover de hora (lavadora, termo, coche…) para ahorrar. Pasa en `aparatos` "
                    "TODOS los que te haya dicho en la conversación (lista de {nombre, cantidad, potencia_w, horas_dia, usos_semana, kwh_uso} con lo que sepas; "
                    "los típicos se completan solos), o texto («nevera, 2 teles 4 h, lavadora 5 por semana»). Con cuenta: accion=añadir/quitar "
                    "los guarda en su lista, ver/calcular sin aparatos usa su lista guardada, guardar la sustituye.",
                    "aparatos, accion (calcular|añadir|quitar|ver|guardar), precio_fijo (€/kWh)"),
    "vhf": ("VHF AHORA: esporádica E con spots reales de PSKReporter (últimos 15 min) en 6m, 4m o 2m (si se abre, hacia dónde y hasta dónde llegaría "
            "desde su QTH, MUF estimada y si el 2 m puede abrirse) y tropo por direcciones (8 rumbos a 150 km, 24 h).", "lugar, banda (6m|4m|2m)"),
    "condiciones_hf": ("Índices solares y condiciones HF actuales.", ""),
    "repetidores": ("Repetidores de radioafición cercanos a un lugar.", "lugar, km, banda (2m|70cm…), modo (FM|DMR…)"),
    "cobertura_radio": ("QUÉ REPETIDORES LLEGAN a un lugar según su cobertura estimada sobre el relieve (DMR por defecto; también FM, D-STAR, C4FM), "
                        "con frecuencia, desplazamiento, color code o subtono.", "lugar, modo (DMR|FM|D-STAR|C4FM), banda (2m|70cm)"),
    "memorias_radio": ("MEMORIAS PARA LA EMISORA: repetidores de una zona listos para programar (frecuencia, desplazamiento, subtono, color code); "
                       "en la app se descargan en CSV de CHIRP.", "lugar, km, modo (FM|DMR…), banda"),
    "radio_ruta": ("RADIO POR EL CAMINO: qué repetidores llegan a lo largo de una ruta, % con cobertura, huecos y los que más camino cubren.",
                   "ruta_guardada (nombre) o desde, vias, hasta; modo (FM|DMR…)"),
    "favoritos_radio": ("Tus repetidores y emisoras FAVORITOS (y si los DMR están conectados a BrandMeister); con accion=anadir e indicativo "
                        "guarda un repetidor, y con emisora guarda una radio (RAC1, France Inter…).", "accion (ver|anadir), indicativo o emisora"),
    "buscar_radio": ("BUSCAR UNA RADIO por su nombre (RAC1, Catalunya Ràdio, Cadena SER, France Inter, Canal Sur…): en qué frecuencia "
                     "FM o bloque DAB+ se oye cerca de un lugar y si llega (estado llega, probable si aún no está calculada, improbable o no_llega).", "emisora, lugar (opcional)"),
    "sintonizar_ruta": ("SINTONIZA POR EL CAMINO: en qué frecuencia oír una radio en cada tramo de una ruta y dónde cambiar; sin emisora, "
                        "qué radios se oyen en más parte del camino.", "emisora (opcional), ruta_guardada (nombre) o desde, vias, hasta"),
    "proponer_repetidor": ("PROPONER un repetidor nuevo, corregir uno (frecuencia, subtono…) o avisar de una baja; lo revisa la "
                           "administración antes de publicarlo.", "accion (nuevo|corregir|baja), indicativo, frecuencia, desplazamiento_khz, "
                           "subtono, modo, localizador o lugar, comentario"),
    "memorias_fm": ("RADIOS FM PARA PROGRAMAR en la emisora o el receptor (canales de solo recepción): de las emisoras que digas, de tus "
                    "radios favoritas o las que se oyen en un lugar; en la app se descargan en CSV de CHIRP.", "lugar, emisoras (separadas por comas) o favoritas=sí"),
    "nombrar_emisora": ("PROPONER QUÉ RADIO ES una FM sin nombre en los datos oficiales («el 87.7 en Sabadell es RAC1»): se publica al "
                        "revisarla y entonces se encuentra al buscar la radio.", "frecuencia (MHz), nombre, lugar (opcional), comentario"),
    "cambios_favoritos": ("CAMBIOS EN TUS RADIOS FAVORITAS («¿ha cambiado algo de mis radios?»): emisores nuevos o dados de baja y nombres "
                          "de emisora aprobados que afectan a tus favoritos, de los últimos días.", "dias (opcional, 90 por defecto)"),
    "datos_radio": ("DE CUÁNDO SON LOS DATOS DE RADIO FM/DAB+: última comprobación de la Arcom (Francia, cada mes) y del MTDFP "
                    "(España), emisores nuevos y bajas aplicados y próxima comprobación.", ""),
    "mis_propuestas": ("Tus PROPUESTAS DE REPETIDORES y de NOMBRES DE EMISORAS y en qué estado están (pendiente, aprobada, rechazada) y la "
                       "nota de la revisión.", ""),
    "revisar_propuestas": ("REVISAR PROPUESTAS de la comunidad, repetidores y nombres de emisoras (solo cuentas de revisión): sin id, lista "
                           "las pendientes; con id (número para repetidores, «n» + número para nombres de emisora) y aprobar=sí|no, la "
                           "resuelve (la publica y avisa a quien la hizo).", "id, aprobar (sí|no), nota"),
    "estado_servicio": ("ESTADO DEL SERVICIO: si las previsiones salen de datos guardados (límite de Open-Meteo), coberturas de radio "
                        "pendientes, repetidores, APRS y si AEMET limita las consultas (sus avisos salen entonces de lo guardado; di de cuándo). "
                        "Úsala si algo parece viejo o falla.", ""),
    "parte_del_dia": ("PARTE DEL DÍA de un lugar («¿qué me espera hoy en X?», «mi resumen de la mañana»): mínima y máxima, lluvia, racha, "
                      "aviso, la mejor actividad de hoy y, si lo pide, la luz más barata. Para recibirlo cada mañana: crear_alerta tipo parte.", "lugar, luz (sí|no)"),
    "paquete_zona": ("PAQUETE SIN CONEXIÓN («voy a X y no habrá cobertura»): qué lleva el paquete de esa zona (previsión, avisos, repetidores "
                     "cercanos con frecuencia y tono, FM y DAB+). Dile que en la app se guarda en Planificar › Sin conexión.", "lugar, radio_km (opcional)"),
    "panorama_hoy": ("PANORAMA DE HOY de un lugar en una consulta («¿cómo pinta hoy en X?», «resúmeme el día»): resumen de la previsión, "
                     "avisos oficiales, salida y puesta de sol, mar si es costa y la mejor ventana de cada actividad.", "lugar"),
    "rendimiento": ("RENDIMIENTO del servicio y de la app («¿va lenta la app?», «¿qué tarda más?»): rutas más lentas, tiempo hasta ver datos "
                    "en Hoy y arranque por build. Explícalo en llano (la mitad de las veces / en el peor 5 %).", "dias (opcional)"),
    "al_volante": ("RESUMEN AL VOLANTE («voy conduciendo, ¿qué me espera?», «¿qué pongo para escuchar X aquí?»): lluvia de la próxima hora, "
                   "rachas fuertes, avisos y en qué frecuencia se oye una radio donde estás. Da una frase para leer en voz alta.", "lugar, radio (opcional)"),
    "salida_directo": ("SALIDA EN DIRECTO («estoy fuera, ¿cómo va?»): lluvia de la próxima hora, rachas ahora, minutos de luz que quedan, "
                       "avisos oficiales y si llegarás con luz.", "lugar, hasta (hora de llegada HH:MM)"),
    "radio_fm": ("EMISORAS DE RADIO FM que se oyen en un lugar (España y Francia) según la cobertura de cada centro emisor, centros cercanos y "
                 "quién emite en una frecuencia («¿qué es el 93.0 aquí?»).", "lugar, mhz"),
    "radio_dab": ("RADIO DIGITAL DAB+ en un lugar: bloques y frecuencias de las redes estatales (España) o centros DAB+ (Francia).", "lugar"),
    "repetidor_bm": ("Estado de un repetidor DMR en BrandMeister: si está conectado ahora y sus grupos de habla (talkgroups) estáticos por slot.", "indicativo (ED3ZAQ…)"),
    "enlace_radio": ("PERFIL DE UN ENLACE entre dos puntos (un lugar y otro lugar o un repetidor): línea de vista, zona de Fresnel, obstáculo, "
                     "pérdidas y margen («¿llego desde aquí a…?»).", "lugar, destino (lugar) o repetidor (indicativo), h1_m, h2_m, freq_mhz, pot_w"),
    "calculadora_radio": ("Calculadoras de radio: antena (freq_mhz), potencia (w o dbm, ganancia_dbi, perdidas_db), cable (cable rg58|rg213|h155|aircell7|"
                          "ecoflex10|lmr400…, metros, freq_mhz, w), roe (roe o w_directa y w_reflejada), horizonte (h1_m, h2_m), espacio_libre (km, freq_mhz).",
                          "tipo, y los datos de ese tipo"),
    "satelites": ("Próximos pasos de satélites de radioafición.", "lugar, horas"),
    "astro": ("Sol y luna: orto, ocaso, fase.", "lugar"),
    "portatil": ("Mejor momento para operar en portátil al aire libre.", "lugar"),
    "ventanas_radio": ("Ventanas para operar en radio en un lugar.", "lugar, modo (fijo|portatil)"),
    "guardar_lugar": ("Propone guardar un lugar en los favoritos de la persona (ella confirma con un botón).", "lugar"),
    "usar_como_mi_ubicacion": ("Propone fijar un lugar como «Mi ubicación» (ella confirma con un botón).", "lugar"),
    "anotar_qso": ("Propone anotar un contacto (QSO) en el cuaderno QSL (ella confirma con un botón; no se guarda nada antes).", "indicativo, banda, modo, frecuencia_mhz, rst_enviado, rst_recibido, nombre, locator, notas"),
    "avisar_paso": ("Propone un aviso 5 min antes del próximo paso de un satélite sobre un lugar (ella confirma; suena aunque cierre la pestaña si tiene las notificaciones activadas).", "satelite (ISS, SO-50…), lugar"),
    "recordar": ("Propone recordar una preferencia de la persona para futuras respuestas (ella confirma con un botón). SOLO si ella lo pide («recuerda que…») y nunca datos personales, de salud o creencias.", "texto (≤140 caracteres), categoria (actividad, lugar, radio, unidades, estilo, otro)"),
    "locator": ("Locator Maidenhead de un lugar, o coordenadas de un locator.", "lugar o locator"),
    "probabilidades": ("Probabilidades de los conjuntos (122 escenarios de ECMWF, ICON y GEFS): probabilidad de lluvia por día y por tramo de 3 h, "
                       "máximas y mínimas en percentiles y rachas. Úsala para «¿qué probabilidad hay de…?» o cuando haya dudas entre modelos.", "lugar"),
    "proximas_horas": ("Tiempo de este momento (temperatura y humedad ajustadas a las estaciones oficiales cercanas; `actual.fuente` dice si es "
                       "medida o del modelo), lluvia cada 15 min en las próximas 3 h y si las estaciones cercanas miden lluvia ahora («¿me mojo si salgo ya?»).", "lugar"),
    "fiabilidad": ("CUÁNTO FIARSE de la previsión aquí: error típico de temperatura y viento y % de aciertos de si llueve o no de la previsión de "
                   "Guilda (30 días, a 24 h, frente a estaciones oficiales), mejor modelo por variable, y la previsión OFICIAL de AEMET del municipio "
                   "comparada día a día con la de Guilda. Úsala para dar cifras concretas de confianza.", "lugar"),
    "acierto_modelos": ("Qué modelo acierta más la temperatura en esa zona (últimos 30 días frente a estaciones oficiales) y cuánto mejora la previsión corregida de Guilda.", "lugar"),
    "cluster_dx": ("Spots recientes del clúster DX (quién se oye y dónde).", "banda (20m, 40m…), modo (CW, SSB, FT8…)"),
    "aprs_cerca": ("Estaciones APRS activas cerca de un lugar (móviles, fijas, meteo).", "lugar, km"),
    "planificar_salida": ("Semáforo por tramos de una salida a la montaña, en carretera o en el mar, con mejor hora de salida y equipo.",
                          "desde, hasta, perfil (monte|carretera|mar), salida (ISO opcional), ruta_guardada (nombre de una ruta suya, en vez de desde/hasta)"),
    "parte_salida": ("Crea un PARTE DE SALIDA para compartir con el grupo: enlace público (sin cuenta, caduca en 7 días) con hora de salida, llegada y hora "
                     "límite para darse la vuelta, ocaso, tramos críticos, avisos oficiales, equipo y plan B. Dile que el enlace lo ve quien lo tenga.",
                     "ruta_guardada o desde/hasta/vias, modo (foot|car), salida (ISO), grupo, plan_b, titulo"),
    "diario_salidas": ("Diario de salidas de la persona: accion lista (sus salidas), apuntar (guarda una salida con lo que prevé la previsión a su hora de paso), "
                       "repasar (compara lo previsto con lo medido por las estaciones cercanas y da un veredicto), valorar (valoracion 1-5, vuelta si se dio la vuelta) "
                       "o limites (con qué rachas, frío y lluvia previstos disfrutó o se dio la vuelta).",
                       "accion, nombre, ruta_guardada o desde/hasta, inicio (ISO), valoracion (1-5), vuelta (sí/no), notas"),
    "recorridos": ("Recorridos GRABADOS por la persona con la app (modo Strava: caminatas, carreras, bici): accion lista (los últimos y los totales de 7 días, "
                   "30 días y el año), ver (uno: distancia, tiempo en movimiento, ritmo, desnivel, parciales por km y el tiempo que midieron las estaciones), "
                   "como_ruta (lo guarda como ruta para planificar la próxima vez con la previsión) o renombrar (nombre_nuevo).",
                   "accion, nombre (o parte del nombre; sin él, el último), nombre_nuevo"),
    "importar_ruta": ("Importa una ruta desde un ENLACE directo a un fichero GPX, KML, KMZ, TCX o GeoJSON y la guarda en su cuenta. Los enlaces de páginas de "
                      "Wikiloc, Strava, Komoot o AllTrails no se pueden bajar sin la sesión de la persona: dile que descargue allí el GPX y lo abra con "
                      "Meteo Guilda (o lo comparta con la app).",
                      "url, nombre, modo (foot|car)"),
    "crear_alerta": ("Propone crear una alerta (ella confirma con un botón): tiempo en un lugar (variable viento|racha|lluvia|oleaje|helada|calor|nieve|aviso y umbral "
                     "en km/h, mm, m, °C (helada: salta si la mínima baja hasta ese valor, p. ej. 0), cm de nieve o nivel 1-3) o condiciones de HF "
                     "(modo mejora|tormenta, kp para tormenta, o modo banda con banda 160m…10m y lugar: avisa cuando esa banda se abre allí) o buen mar "
                     "(tipo mar con lugar costero y actividad baño|kayak|paddle|vela|surf|pesca: avisa cuando se abre una franja buena de día en 24 h) "
                     "o esporádica E (tipo es con lugar = su QTH y banda 6m|4m|2m: avisa cuando PSKReporter ve una nube de Es en el salto desde allí) "
                     "o parte del día (tipo parte con lugar, hora 0-23 (7), actividades sí|no, luz sí|no: cada mañana el resumen del día) "
                     "o energía (tipo energia con lugar, kwp, consumo_kwh, duracion_h: cada noche, la mejor franja de luz y sol de mañana) "
                     "o montaña (tipo montana con lugar = cumbre, altitud, variable nieve|cota|viento|aludes y umbral en cm, m, km/h o nivel 1-5) "
                     "o precio de la luz (tipo luz, sin lugar: modo barata = cuando empieza la franja más barata del día, umbral = cuando baja "
                     "de umbral €/kWh, manana = resumen de los precios de mañana por la noche; duracion_h del bloque).",
                     "tipo (meteo|hf|mar|es|energia|montana|luz), lugar, altitud, kwp, consumo_kwh, duracion_h, variable, umbral, modo, banda, kp, actividad"),
    "conversaciones": ("Busca en las conversaciones anteriores que la persona guardó en su cuenta (título y fragmentos) para retomar lo que se habló "
                       "(«lo que hablamos de la ruta del sábado»). Solo si ella se refiere a algo hablado antes.", "consulta (palabras clave)"),
}


def catalogo_texto() -> str:
    filas = [f"- {n}({a}): {d}" if a else f"- {n}: {d}" for n, (d, a) in CATALOGO.items()]
    return (
        "\n\nHERRAMIENTAS. Puedes consultar datos reales tú mismo para cualquier lugar, no solo el que se está viendo. Para llamar a una escribe, "
        "sola en su línea y sin nada más en esa línea, `<tool>{\"name\":\"NOMBRE\",\"args\":{...}}</tool>` (hasta 4 por mensaje). "
        "Recibirás el resultado y entonces respondes. Los argumentos `lugar`/`desde`/`hasta` admiten el nombre de un pueblo o ciudad tal como lo diría "
        "una persona («Sitges», «Vielha»), «aquí» o «mi ubicación»: la búsqueda del pueblo es automática, no hace falta buscar antes. "
        "Si hay varios con el mismo nombre añade la comarca o el país («Santa Cruz, Tenerife»).\n" + "\n".join(filas) +
        "\nUsa herramientas cuando pidan un lugar distinto del que ya tienes en los datos, o algo que esos datos no traen (mar, aire, repetidores, "
        "satélites, rutas…). No las uses para lo que ya está en «Datos del lugar». Tras recibir resultados, responde con ellos sin repetir la llamada. "
        "Cuando hayas usado un lugar, di cuál (con su comarca) para que se vea que es el correcto. Si una herramienta falla, dilo sin inventar."
    )


_RE = re.compile(r"<tool>\s*(\{.*?\})\s*</tool>", re.S)


def parse(text: str) -> list[dict]:
    out = []
    for m in _RE.finditer(text or ""):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("name") in CATALOGO:
            a = d.get("args")
            out.append({"name": d["name"], "args": a if isinstance(a, dict) else {}})
    return out[:MAX_LLAMADAS]


def limpiar(text: str) -> str:
    return re.sub(r"</?tool>", "", _RE.sub("", text or "")).strip()


def encoger(obj: Any, prof: int = 0) -> Any:
    """Recorta listas y números para que el resultado quepa en el contexto de modelos pequeños."""
    if isinstance(obj, float):
        return round(obj, 2)
    if isinstance(obj, str):
        return obj[:200]
    if isinstance(obj, dict):
        return {k: encoger(v, prof + 1) for k, v in obj.items() if v is not None and k not in ("geometria", "series", "polyline")}
    if isinstance(obj, list):
        return [encoger(v, prof + 1) for v in obj[:8 if prof else 10]]
    return obj


def texto(obj: Any) -> str:
    s = json.dumps(encoger(obj), ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= MAX_CHARS else s[:MAX_CHARS] + "…[recortado]"


@dataclass
class Entorno:
    """Lo que la herramienta necesita saber de la petición: cliente HTTP de la app, IP real y los lugares conocidos."""
    app: Any
    http: httpx.AsyncClient
    ip: str = ""
    viendo: dict | None = None        # {lat, lon, name}
    casa: dict | None = None          # «Mi ubicación»
    memoria: bool = False             # la persona ha activado la memoria de preferencias (opt-in, ver memoria.py)
    sub: str | None = None            # su cuenta: para buscar en sus conversaciones guardadas (conversaciones.py)
    usados: list[dict] = field(default_factory=list)   # lugares resueltos, para enlazarlos en la web


class ErrorHerramienta(Exception):
    pass


async def _api(env: Entorno, method: str, path: str, cuenta: bool = False, **kw) -> Any:
    """Llamada interna a la API. Con `cuenta`, en nombre de la persona (sus rutas guardadas, su diario), igual que el MCP."""
    h = {"x-forwarded-for": env.ip} if env.ip else {}
    if cuenta:
        if not env.sub:
            raise ErrorHerramienta("Esto es de tu cuenta: inicia sesión en Guilda")
        h |= {"x-admin-token": os.environ.get("MG_ADMIN_TOKEN", ""), "x-act-as": env.sub}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://asistente", timeout=60, headers=h) as c:
        r = await c.request(method, path, **kw)
    if r.status_code >= 400:
        try:
            det = r.json().get("detail", r.text)
        except ValueError:
            det = r.text
        raise ErrorHerramienta(f"{r.status_code}: {det}")
    return r.json()


def _num_es(v: Any) -> float:
    """«1.500 m», «2,5», «3010 m» → número (el punto de miles español no es decimal)."""
    s = re.sub(r"[^\d.,-]", "", str(v))
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    return float(s.replace(",", "."))


_NUM = r"(\d+(?:[.,]\d+)?)"


def _aparato_de_texto(t: str) -> dict | None:
    """«2 teles 4 h», «lavadora 5 veces por semana», «estufa de 2000 W 3 h», «coche 12 kWh 2 cargas a la semana» → aparato."""
    t = t.strip(" .")
    if not t:
        return None
    d: dict = {}
    if m := re.search(_NUM + r"\s*(kw|w)\b(?!h)", t, re.I):
        d["potencia_w"] = _num_es(m[1]) * (1000 if m[2].lower() == "kw" else 1)
    if m := re.search(_NUM + r"\s*kwh", t, re.I):
        d["kwh_uso"] = _num_es(m[1])
    if m := re.search(_NUM + r"\s*(?:veces|lavados|lavadoras|usos|cargas|coladas|ciclos)?\s*(?:a la|por|/|cada)\s*semana", t, re.I):
        d["usos_semana"] = _num_es(m[1])
    elif m := re.search(_NUM + r"\s*(?:veces|usos|cargas)?\s*(?:al|por|/)\s*d[ií]a", t, re.I):
        d["usos_semana"] = _num_es(m[1]) * 7
    if m := re.search(_NUM + r"\s*(?:h|horas?)\b", t, re.I):
        d["horas_dia"] = _num_es(m[1])
    elif m := re.search(_NUM + r"\s*min(?:utos)?\b", t, re.I):
        d["horas_dia"] = round(_num_es(m[1]) / 60, 2)
    if re.search(r"\btodo el d[ií]a\b|24 ?h", t, re.I):
        d["horas_dia"] = 24
    if m := re.match(r"\s*(\d{1,2})\s+(?!kw|w\b|h\b|horas?\b)", t, re.I):
        d["cantidad"] = int(m[1])
    nombre = re.sub(r"\b(de|con|unos?|unas?|las?|los?|el|mi|mis)\b", " ", re.sub(r"\d+(?:[.,]\d+)?\s*(?:kwh|kw|w|h|horas?|min(?:utos)?|veces|usos|cargas|lavados|coladas|ciclos)?\b", " ", t, flags=re.I), flags=re.I)
    nombre = re.sub(r"\b(veces|por|a|al|semana|d[ií]a|horas?|cada|todo|usos|cargas|lavados)\b", " ", nombre, flags=re.I)
    d["nombre"] = re.sub(r"\s+", " ", nombre).strip(" ,.-")[:60] or t[:60]
    return d


def _aparatos_de(v: Any) -> list[dict]:
    """Lo que pasa el modelo (lista de dicts, lista de textos o un texto con comas) → lista para /api/energia/consumo."""
    if v in (None, "", []):
        return []
    items = v if isinstance(v, list) else re.split(r"\s*(?:[;,\n]|\by\b)\s*", str(v))
    out = []
    campos = {"potencia_w": 0, "horas_dia": 24, "standby_w": 200, "kwh_uso": 150, "usos_semana": 70, "kwh_dia": 300}
    for x in items[:60]:
        if isinstance(x, str):
            d = _aparato_de_texto(x)
            if d:
                out.append(d)
            continue
        if not isinstance(x, dict):
            continue
        d = {"nombre": str(x.get("nombre") or x.get("id") or "")[:60] or None, "id": x.get("id") if isinstance(x.get("id"), str) else None}
        for k, hi in campos.items():
            if x.get(k) not in (None, ""):
                try:
                    d[k] = min(25000.0 if k == "potencia_w" else float(hi), max(0.0, _num_es(x[k])))
                except ValueError as e:
                    raise ErrorHerramienta(f"Valor no válido para {k} de «{d['nombre']}»") from e
        if x.get("cantidad") not in (None, ""):
            try:
                d["cantidad"] = min(50, max(1, int(_num_es(x["cantidad"]))))
            except ValueError:
                pass
        if isinstance(x.get("desplazable"), bool):
            d["desplazable"] = x["desplazable"]
        out.append({k: v2 for k, v2 in d.items() if v2 is not None})
    return [d for d in out if d.get("nombre") or d.get("id")]


def _clave_aparato(d: dict) -> str:
    from . import consumo_luz
    b = consumo_luz.buscar(d.get("id")) or consumo_luz.buscar(d.get("nombre"))
    return b["id"] if b else consumo_luz._norm(d.get("nombre") or "")


async def _consumo_luz(env: Entorno, a: dict) -> dict:
    accion = str(a.get("accion") or "calcular").lower().replace("anadir", "añadir")
    nuevos = _aparatos_de(a.get("aparatos") or a.get("aparato"))
    precio = None
    if a.get("precio_fijo") not in (None, ""):
        try:
            precio = min(2.0, max(0.01, _num_es(a["precio_fijo"])))
        except ValueError as e:
            raise ErrorHerramienta("Precio fijo no válido (€/kWh)") from e
    lista, guardados = nuevos, False
    if accion in ("añadir", "quitar", "guardar", "ver") or (not nuevos and env.sub):
        if not env.sub:
            if accion == "calcular" or not nuevos:
                raise ErrorHerramienta("Para usar o guardar tu lista de aparatos inicia sesión; sin cuenta, dime los aparatos y lo calculo")
            accion = "calcular"
        else:
            mios = (await _api(env, "GET", "/api/energia/aparatos/mios", cuenta=True))["aparatos"]
            if accion == "añadir":
                nuevas = {_clave_aparato(d) for d in nuevos}
                lista = [d for d in mios if _clave_aparato(d) not in nuevas] + nuevos
            elif accion == "quitar":
                fuera = {_clave_aparato(d) for d in nuevos}
                lista = [d for d in mios if _clave_aparato(d) not in fuera]
            elif accion == "guardar":
                lista = nuevos
            else:
                lista = mios
            if accion in ("añadir", "quitar", "guardar"):
                await _api(env, "PUT", "/api/energia/aparatos/mios", cuenta=True, json={"aparatos": lista})
                guardados = True
    if not lista:
        if guardados:
            return {"guardados": True, "aparatos": [], "frase": "Tu lista de aparatos ha quedado vacía."}
        raise ErrorHerramienta("Dime qué aparatos tienes enchufados (y, si lo sabes, potencia y horas de uso)")
    body: dict = {"aparatos": lista}
    if precio:
        body["precio_fijo"] = precio
    if env.casa:
        body["lat"], body["lon"] = env.casa["lat"], env.casa["lon"]
    r = await _api(env, "POST", "/api/energia/consumo", json=body)
    filas = [{k: f.get(k) for k in ("nombre", "cantidad", "kwh_dia", "kwh_mes", "eur_mes", "pct", "suposicion", "mejor")} for f in r["aparatos"]]
    return {"frase": r["frase"], "total": r["total"], "precio": r["precio"], "aparatos": filas, "avisos": r.get("avisos") or [],
            "guardados": guardados, "nota": r.get("nota")}


async def resolver(env: Entorno, q: Any) -> dict:
    """Nombre -> {name, lat, lon}. Admite «aquí»/«mi ubicación», «lat,lon» o un nombre de lugar."""
    if isinstance(q, dict) and "lat" in q and "lon" in q:
        return {"name": str(q.get("name") or f"{float(q['lat']):.3f}, {float(q['lon']):.3f}"), "lat": float(q["lat"]), "lon": float(q["lon"])}
    s = str(q or "").strip()
    if not s:
        if env.viendo:
            return env.viendo
        raise ErrorHerramienta("Falta el lugar")
    if re.fullmatch(r"-?\d+(\.\d+)?\s*,\s*-?\d+(\.\d+)?", s):
        la, lo = (float(x) for x in s.split(","))
        return {"name": f"{la:.3f}, {lo:.3f}", "lat": la, "lon": lo}
    if s.lower() in ("aqui", "aquí", "mi ubicacion", "mi ubicación", "donde estoy", "casa"):
        r = env.casa or env.viendo
        if not r:
            raise ErrorHerramienta("No hay «Mi ubicación» guardada: pídele que la active en Ajustes o que diga el nombre del lugar")
        return r
    hits = await geocode.search(env.http, s, count=5)
    if not hits and "," in s:                       # «Santa Cruz, Tenerife» -> prueba con la primera parte y filtra por el resto
        hits = await geocode.search(env.http, s.split(",")[0].strip(), count=8)
    if not hits:
        raise ErrorHerramienta(f"No he encontrado ningún lugar llamado «{s}»")
    if "," in s:
        resto = s.split(",", 1)[1].strip().lower()
        fil = [h for h in hits if resto in " ".join(str(h.get(k) or "") for k in ("admin1", "admin2", "country", "cc")).lower()]
        hits = fil or hits
    h = hits[0]
    sub = ", ".join(x for x in (h.get("admin2") or h.get("admin1"), h.get("country")) if x)
    return {"name": h["name"] + (f" ({sub})" if sub else ""), "lat": h["lat"], "lon": h["lon"], "ele": h.get("ele")}


def _lug(env: Entorno, p: dict) -> dict:
    d = {"name": p["name"], "lat": round(p["lat"], 4), "lon": round(p["lon"], 4)}
    if d not in env.usados:
        env.usados.append(d)
    return d


_TIEMPO = re.compile(r"tiempo|llov|lluvi|chub|temperatur|viento|fr[ií]o|calor|nube|nublad|nieve|nevar|niebla|previsi|pron[oó]stico|ma[ñn]ana|hoy\b|esta (tarde|noche)|fin de semana|s[aá]bado|domingo|lunes|martes|mi[eé]rcoles|jueves|viernes|paraguas|abrigo|\bropa\b|salir|caminar|excursi[oó]n|playa|helada|tormenta", re.I)


def es_pregunta_de_tiempo(texto: str) -> bool:
    return bool(_TIEMPO.search(texto or ""))


def lugar_de_contexto(texto: str, env: "Entorno") -> dict | None:
    """El lugar al que se refiere la pregunta cuando no nombra otro: «aquí/mi ubicación» -> Mi ubicación; si no, el que se está viendo."""
    aqui = re.search(r"\baqu[ií]\b|mi ubicaci[oó]n|donde estoy|\bcasa\b", texto or "", re.I)
    return (env.casa or env.viendo) if aqui else (env.viendo or env.casa)


async def _ruta_guardada(env: Entorno, nombre: Any) -> dict:
    from . import rutas_guardadas
    if not env.sub:
        raise ErrorHerramienta("Las rutas guardadas son de tu cuenta: inicia sesión en Guilda")
    r = await asyncio.to_thread(rutas_guardadas.por_nombre, env.sub, str(nombre or ""))
    if not r:
        mias = [x["nombre"] for x in await asyncio.to_thread(rutas_guardadas.de_persona, env.sub)][:12]
        raise ErrorHerramienta(f"No tienes ninguna ruta guardada que se llame «{nombre}»" + (f". Tus rutas: {', '.join(mias)}" if mias else ""))
    return r


async def _puntos_o_ruta(env: Entorno, a: dict) -> tuple[dict, list[dict], str]:
    """(campos para la API: ruta_id o waypoints, lugares resueltos, nombre para mostrar)."""
    if a.get("ruta_guardada"):
        r = await _ruta_guardada(env, a["ruta_guardada"])
        return {"ruta_id": r["id"]}, [], r["nombre"]
    ps = await asyncio.gather(*(resolver(env, x) for x in [a.get("desde"), *(a.get("vias") or []), a.get("hasta")] if x))
    if len(ps) < 2:
        raise ErrorHerramienta("Indica desde dónde y hasta dónde, o el nombre de una ruta guardada")
    for p in ps:
        _lug(env, p)
    return {"waypoints": [{"lat": p["lat"], "lon": p["lon"], "nombre": p["name"][:80]} for p in ps]}, ps, " → ".join(p["name"] for p in ps)


def _m(x, k="mean"):
    return x.get(k) if isinstance(x, dict) else x


def tarjeta_prevision(p: dict, datos: dict) -> dict | None:
    """Datos estructurados para pintar la tarjeta en el chat (la IA no los toca: salen tal cual de los modelos)."""
    pasos = datos.get("tramos") or []
    if not pasos:
        return None
    a = pasos[0]
    return {"tipo": "prevision", "lugar": p["name"], "lat": round(p["lat"], 4), "lon": round(p["lon"], 4),
            "ahora": {"temp": _m(a.get("temp_c")), "viento": _m(a.get("viento_kmh")), "dir": a.get("viento_dir_txt"), "lluvia": _m(a.get("lluvia_mm")),
                      "nubes": _m(a.get("nubes_pct")), "confianza": a.get("confianza")},
            "serie": [_m(t.get("temp_c")) for t in pasos[:12]],
            "lluvia": [_m(t.get("lluvia_mm")) for t in pasos[:12]], "viento_serie": [_m(t.get("viento_kmh")) for t in pasos[:12]],
            "horas": [t.get("time") for t in pasos[:12]], "modelos": len(datos.get("modelos") or []), "contraste": datos.get("contraste"),
            "dias": [{k: d.get(k) for k in ("fecha", "temp_min_c", "temp_max_c", "lluvia_mm", "racha_max_kmh")} for d in (datos.get("dias") or [])[:4]]}


def tarjeta_comparar(r: dict) -> dict | None:
    """Tarjeta de comparación: una fila por lugar con las cifras de 48 h tal cual salen de los modelos."""
    ls = [{k: f.get(k) for k in ("nombre", "lat", "lon", "ahora_c", "min_c", "max_c", "lluvia_48h_mm", "racha_max_kmh")} for f in (r.get("lugares") or [])]
    return {"tipo": "comparar", "lugares": ls, "veredicto": (r.get("veredicto") or [])[:3]} if len(ls) >= 2 else None


def tarjeta_mar(p: dict, r: dict) -> dict | None:
    if not r.get("hay_mar"):
        return None
    hs = r.get("horas") or []
    return {"tipo": "mar", "lugar": p["name"], "lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "ahora": r.get("ahora"), "maximo": r.get("maximo_48h"),
            "serie": [h.get("ola_m") for h in hs[::3][:16]], "horas": [h.get("hora") for h in hs[::3][:16]]}


def tarjeta_satelites(p: dict, r: dict) -> dict | None:
    ps = [{k: x.get(k) for k in ("satelite", "aos", "aos_az", "max_el", "duracion_s")} for x in (r.get("pasos") or [])[:4]]
    return {"tipo": "satelites", "lugar": p["name"], "pasos": ps} if ps else None


_LIMITES = ("temp_min", "temp_max", "viento_max", "racha_max", "lluvia_max", "prob_lluvia_max", "nubes_max", "humedad_max")


def _num(x: Any) -> float | None:
    try:
        return float(str(x).replace(",", ".")) if x not in (None, "") else None
    except ValueError:
        return None


def _actividad_de_args(a: dict, nombre: str) -> dict:
    """Actividad (como ActividadIn) a partir de lo que dice la persona: una plantilla y/o límites sueltos."""
    from . import activities, mis_actividades
    clave = next((k for k, v in activities.ACTIVITIES.items() if nombre and (nombre in k or nombre in v["label"].lower() or k in nombre)), None)
    lim = mis_actividades.limites_de_plantilla(clave) if clave else {}
    lim.update({k: _num(a[k]) for k in _LIMITES if _num(a.get(k)) is not None})
    act: dict[str, Any] = {"nombre": (str(a.get("actividad") or "").strip() or (activities.ACTIVITIES[clave]["label"] if clave else "Actividad"))[:40],
                           "base": clave, "limites": lim or None, "duracion_h": int(_num(a.get("duracion_h")) or 2)}
    if clave:
        d, h = activities.ACTIVITIES[clave]["horas"]
        act["desde"], act["hasta"] = d, h or 24
    for k in ("desde", "hasta"):
        if _num(a.get(k)) is not None:
            act[k] = int(_num(a[k]))
    if isinstance(a.get("dias"), list):
        act["dias"] = [int(x) for x in a["dias"] if _num(x) is not None]
    if not act["limites"]:
        raise ErrorHerramienta("Dime la actividad (senderismo, ciclismo, dron, colada, estrellas, playa o una tuya guardada) o algún límite (temperatura, viento, rachas, lluvia)")
    return act


async def _mejor_momento(env: Entorno, a: dict, out: dict) -> dict:
    nombre = str(a.get("actividad") or "").strip().lower()
    accion = str(a.get("accion") or "consultar").strip().lower()
    p = await resolver(env, a.get("lugar")) if a.get("lugar") else None
    if p:
        out["lugar"] = p["name"]
        _lug(env, p)
    mias = (await _api(env, "GET", "/api/actividades", cuenta=True))["actividades"] if env.sub else []
    if accion == "guardar":
        if not env.sub:
            raise ErrorHerramienta("Guardar actividades es de tu cuenta: inicia sesión en Guilda")
        act = _actividad_de_args(a, nombre)
        sitio = p or env.casa
        if sitio:
            act["lugar"] = {"lat": sitio["lat"], "lon": sitio["lon"], "nombre": sitio.get("name")}
        act["avisar"] = str(a.get("avisar") or "").lower() in ("true", "sí", "si", "1", "yes") and bool(sitio)
        r = await _api(env, "POST", "/api/actividades", cuenta=True, json=act)
        v = await _api(env, "GET", f"/api/actividades/{r['id']}/ventanas", cuenta=True)
        return {**out, "ok": True, "resultado": {"guardada": r, "frase": v["frase"], "ventanas": v["ventanas"][:3], "casi": v["casi"]}}
    sitio = p or env.casa or env.viendo
    coords = {"lat": sitio["lat"], "lon": sitio["lon"]} if sitio else {}
    if not nombre and not any(a.get(k) not in (None, "") for k in _LIMITES):
        if not mias:
            raise ErrorHerramienta("No tienes actividades guardadas: dime cuál (senderismo, ciclismo, dron, colada, estrellas, playa) o tus límites")
        r = await _api(env, "GET", "/api/actividades/mejor", cuenta=True, params=coords)
        return {**out, "ok": True, "resultado": {"actividades": [{k: x.get(k) for k in ("nombre", "lugar", "frase", "proxima", "casi") if x.get(k) is not None}
                                                                for x in r["actividades"]]}}
    mia = next((m for m in mias if nombre and (nombre == m["nombre"].lower() or nombre in m["nombre"].lower())), None)
    if mia and not any(a.get(k) not in (None, "") for k in _LIMITES):
        params = coords if (p or not mia.get("lugar")) else {}
        if not params and not mia.get("lugar"):
            raise ErrorHerramienta("Dime el lugar")
        r = await _api(env, "GET", f"/api/actividades/{mia['id']}/ventanas", cuenta=True, params=params)
        return {**out, "ok": True, "resultado": {k: r[k] for k in ("actividad", "lugar", "frase", "ventanas", "casi", "ahora", "criterio")}}
    if not sitio:
        raise ErrorHerramienta("Dime el lugar")
    act = _actividad_de_args(a, nombre)
    r = await _api(env, "POST", "/api/actividades/probar", json={"actividad": act, **coords})
    return {**out, "ok": True, "resultado": {k: r[k] for k in ("actividad", "frase", "ventanas", "casi", "criterio")}}


async def ejecutar(env: Entorno, nombre: str, a: dict) -> dict:
    """Ejecuta una herramienta; devuelve {nombre, lugar?, ok, resultado|error}."""
    out: dict = {"nombre": nombre}
    try:
        if nombre == "buscar_lugar":
            q = str(a.get("consulta") or a.get("lugar") or "")
            if len(q) < 2:
                raise ErrorHerramienta("Escribe al menos 2 letras")
            res = await _api(env, "GET", "/api/search", params={"q": q})
            out["resultado"] = [{k: h.get(k) for k in ("name", "admin1", "admin2", "country", "lat", "lon", "ele", "pop")} for h in res[:5]]
            for h in res[:1]:
                _lug(env, h)
            return {**out, "ok": True}
        if nombre == "condiciones_hf":
            return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/solar")}
        if nombre == "calculadora_radio":
            prm = {k: str(v)[:20] for k, v in a.items() if isinstance(v, (int, float, str)) and k != "tipo"}
            return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/radio/calculadora", params={"tipo": str(a.get("tipo") or "")[:20], **prm})}
        if nombre == "repetidor_bm":
            ind = str(a.get("indicativo") or "").strip().upper()[:12]
            if len(ind) < 3:
                raise ErrorHerramienta("Indica el indicativo del repetidor")
            reps = [x for x in await _api(env, "GET", "/api/repeaters", params={"q": ind, "mode": "DMR", "limit": 5}) if x.get("dmr_id")]
            if not reps:
                raise ErrorHerramienta(f"No encuentro {ind} en BrandMeister")
            return {**out, "ok": True, "resultado": await _api(env, "GET", f"/api/repeaters/{reps[0]['id']}/brandmeister")}
        if nombre == "enlace_radio":
            pa = await resolver(env, a.get("lugar"))
            prm = {"lat1": pa["lat"], "lon1": pa["lon"]}
            if a.get("repetidor"):
                ind = str(a["repetidor"]).strip().upper()[:12]
                reps = await _api(env, "GET", "/api/repeaters", params={"q": ind, "limit": 5})
                if not reps:
                    raise ErrorHerramienta(f"No encuentro el repetidor {ind}")
                rp = reps[0]
                prm |= {"lat2": rp["lat"], "lon2": rp["lon"], "h1": float(a.get("h1_m") or 1.5), "h2": float(rp.get("height_m") or 10),
                        "freq_mhz": rp["freq_mhz"]}
                destino = f"{rp['callsign']} ({rp.get('city') or rp['name']})"
            else:
                pb = await resolver(env, a.get("destino"))
                prm |= {"lat2": pb["lat"], "lon2": pb["lon"], "h1": float(a.get("h1_m") or 1.5), "h2": float(a.get("h2_m") or 1.5),
                        "freq_mhz": float(a.get("freq_mhz") or 145)}
                destino = pb["name"]
            if a.get("pot_w"):
                prm["pot_w"] = float(a["pot_w"])
            out["lugar"] = f"{pa['name']} → {destino}"
            _lug(env, pa)
            r = await _api(env, "GET", "/api/radio/enlace", params=prm)
            r = {k: v for k, v in r.items() if k != "puntos"} | {"destino": destino}
            return {**out, "ok": True, "resultado": r}
        if nombre == "comparar":
            lst = a.get("lugares") or []
            if not isinstance(lst, list) or not 2 <= len(lst) <= 4:
                raise ErrorHerramienta("Indica entre 2 y 4 lugares")
            ps = await asyncio.gather(*(resolver(env, x) for x in lst))
            pts = ";".join(f"{p['lat']},{p['lon']},{p['name'].replace(',', ' ').replace(';', ' ')}" for p in ps)
            out["lugar"] = ", ".join(p["name"] for p in ps)
            for p in ps:
                _lug(env, p)
            r = await _api(env, "GET", "/api/compare", params={"pts": pts})
            out["tarjeta"] = tarjeta_comparar(r)
            return {**out, "ok": True, "resultado": r}
        if nombre == "ruta":
            campos, _, out["lugar"] = await _puntos_o_ruta(env, a)
            body = {**campos, "mode": "car" if a.get("modo") == "car" else "foot"}
            if body.get("waypoints"):
                body["waypoints"] = [{"lat": w["lat"], "lon": w["lon"]} for w in body["waypoints"]]
            if a.get("salida"):
                body["depart"] = str(a["salida"])
            r = await _api(env, "POST", "/api/route", cuenta="ruta_id" in body, json=body)
            r = {k: r.get(k) for k in ("modo", "distancia_km", "duracion_min", "ascenso_m", "descenso_m", "salida", "nivel_global", "nivel_texto", "ventanas", "muestras")}
            r["muestras"] = [{k: m.get(k) for k in ("d_km", "ele", "t", "nivel", "motivos")} for m in (r.get("muestras") or [])][:8]
            out["tarjeta"] = {"tipo": "ruta", "lugar": out["lugar"], "km": r.get("distancia_km"), "min": r.get("duracion_min"), "asc": r.get("ascenso_m"),
                              "desc": r.get("descenso_m"), "nivel": r.get("nivel_global"), "texto": r.get("nivel_texto"), "modo": r.get("modo")}
            return {**out, "ok": True, "resultado": r}
        if nombre == "anotar_qso":
            cs = str(a.get("indicativo") or "").strip().upper()
            if not re.fullmatch(r"[A-Z0-9]{1,3}[0-9][A-Z0-9]{0,3}[A-Z](/[A-Z0-9]{1,4})?", cs):
                raise ErrorHerramienta("Falta un indicativo válido (por ejemplo EA3XYZ)")
            q = {"call": cs, "band": a.get("banda"), "mode": (str(a["modo"]).upper() if a.get("modo") else None), "freq_mhz": a.get("frecuencia_mhz"),
                 "rst_sent": a.get("rst_enviado"), "rst_rcvd": a.get("rst_recibido"), "name": a.get("nombre"), "grid": a.get("locator"), "notes": (str(a["notas"])[:200] if a.get("notas") else None)}
            try:
                q["freq_mhz"] = float(q["freq_mhz"]) if q["freq_mhz"] not in (None, "") else None
            except (TypeError, ValueError) as e:
                raise ErrorHerramienta("La frecuencia debe ser un número en MHz") from e
            q = {k: (str(v)[:40] if isinstance(v, str) else v) for k, v in q.items() if v not in (None, "")}
            out["tarjeta"] = {"tipo": "accion", "accion": "qso", "lugar": cs, "qso": q}
            return {**out, "ok": True, "resultado": {"propuesta": q, "nota": "Se le ha mostrado un botón de confirmación; no se anota nada hasta que lo pulse. Díselo así."}}
        if nombre == "recordar":
            from fastapi import HTTPException
            from . import memoria
            if not env.memoria:
                raise ErrorHerramienta("La memoria de preferencias está desactivada: la persona puede activarla en Ajustes → Privacidad y memoria")
            try:
                texto, cat = memoria.validar(str(a.get("texto") or ""), str(a.get("categoria") or "otro"))
            except HTTPException as e:
                raise ErrorHerramienta(str(e.detail)) from e
            out["tarjeta"] = {"tipo": "accion", "accion": "memoria", "lugar": texto, "memoria": {"texto": texto, "cat": cat}}
            return {**out, "ok": True, "resultado": {"propuesta": texto, "nota": "Se le ha mostrado un botón «Recordar»; no se guarda nada hasta que lo pulse. Díselo así."}}
        if nombre == "cluster_dx":
            prm = {k: str(a[v])[:12] for k, v in (("banda", "banda"), ("modo", "modo")) if a.get(v)}
            r = await _api(env, "GET", "/api/dxcluster", params=prm)
            r = {"spots": [{k: x.get(k) for k in ("dx", "frecuencia_khz", "banda", "modo", "spotter", "hora", "comentario", "pais")} for x in (r.get("spots") or [])[:12]],
                 "nota": r.get("nota")}
            return {**out, "ok": True, "resultado": r}
        if nombre == "planificar_salida":
            campos, _, out["lugar"] = await _puntos_o_ruta(env, a)
            body: dict = dict(campos)
            if body.get("waypoints"):
                body["waypoints"] = [{"lat": w["lat"], "lon": w["lon"]} for w in body["waypoints"]]
            if a.get("perfil") in ("monte", "carretera", "mar"):
                body["perfil"] = a["perfil"]
            if a.get("salida"):
                body["depart"] = str(a["salida"])
            r = await _api(env, "POST", "/api/salidas", cuenta="ruta_id" in body, json=body)
            r = {k: r.get(k) for k in ("perfil", "disponible", "motivo", "nivel", "texto", "mejor_ventana", "equipo", "tramos_criticos", "nota")}
            return {**out, "ok": True, "resultado": r}
        if nombre == "parte_salida":
            campos, _, out["lugar"] = await _puntos_o_ruta(env, a)
            body = {**campos, "modo": "car" if a.get("modo") == "car" else "foot", "salida": str(a["salida"]) if a.get("salida") else None,
                    **{k: str(a[v])[:n] for k, v, n in (("grupo", "grupo", 80), ("plan_b", "plan_b", 400), ("titulo", "titulo", 80), ("notas", "notas", 600)) if a.get(v)}}
            r = await _api(env, "POST", "/api/partes", cuenta=bool(env.sub), json=body)
            pt = r.get("parte") or {}
            out["tarjeta"] = {"tipo": "parte", "lugar": pt.get("titulo") or out["lugar"], "enlace": r.get("enlace"), "nivel": pt.get("nivel"),
                              "salida": pt.get("salida_hhmm"), "llegada": pt.get("llegada_hhmm"), "hora_limite": pt.get("hora_limite"), "caduca_en_dias": r.get("caduca_en_dias")}
            res = {k: pt.get(k) for k in ("titulo", "dia", "salida_hhmm", "llegada_hhmm", "hora_limite", "hora_limite_motivo", "ocaso_hhmm", "margen_luz_min",
                                          "nivel_texto", "tramos_criticos", "equipo", "avisos", "plan_b")}
            return {**out, "ok": True, "resultado": {**res, "enlace": r.get("enlace"),
                                                     "nota": "Enlace público durante 7 días: quien lo tenga lo ve sin cuenta. Dáselo tal cual."}}
        if nombre == "diario_salidas":
            if not env.sub:
                raise ErrorHerramienta("El diario de salidas es de tu cuenta: inicia sesión en Guilda")
            acc = str(a.get("accion") or "lista").lower()
            if acc == "lista":
                r = await _api(env, "GET", "/api/diario", cuenta=True)
                return {**out, "ok": True, "resultado": (r.get("salidas") or [])[:15]}
            if acc in ("limites", "límites"):
                return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/diario/limites", cuenta=True)}
            if acc == "apuntar":
                campos, ps, lugar = await _puntos_o_ruta(env, a)
                ini = str(a.get("inicio") or a.get("salida") or datetime.now(timezone.utc).isoformat())
                body = {"nombre": str(a.get("nombre") or lugar)[:80], "inicio": ini, "modo": "car" if a.get("modo") == "car" else "foot",
                        "ruta_id": campos.get("ruta_id"), "muestras": [{"lat": w["lat"], "lon": w["lon"]} for w in campos.get("waypoints") or []],
                        "notas": str(a["notas"])[:600] if a.get("notas") else None}
                if a.get("valoracion") not in (None, ""):
                    body["valoracion"] = max(1, min(5, int(a["valoracion"])))
                body["vuelta"] = str(a.get("vuelta") or "").lower() in ("true", "sí", "si", "1", "yes")
                out["lugar"] = lugar
                r = await _api(env, "POST", "/api/diario", cuenta=True, json=body)
                return {**out, "ok": True, "resultado": {k: r.get(k) for k in ("id", "nombre", "inicio", "con_prevision", "valoracion", "vuelta")}}
            from . import diario
            f = await asyncio.to_thread(diario.ultima, env.sub, a.get("nombre")) if env.sub else None
            if not f:
                raise ErrorHerramienta("No encuentro esa salida en tu diario")
            out["lugar"] = f["nombre"]
            if acc == "repasar":
                r = await _api(env, "POST", f"/api/diario/{f['id']}/repaso", cuenta=True)
                return {**out, "ok": True, "resultado": {"nombre": r["nombre"], "inicio": r["inicio"], **(r.get("repaso") or {})}}
            if acc == "valorar":
                cambios = {}
                if a.get("valoracion") not in (None, ""):
                    cambios["valoracion"] = max(1, min(5, int(a["valoracion"])))
                if a.get("vuelta") not in (None, ""):
                    cambios["vuelta"] = str(a["vuelta"]).lower() in ("true", "sí", "si", "1", "yes")
                if a.get("notas"):
                    cambios["notas"] = str(a["notas"])[:600]
                r = await _api(env, "PATCH", f"/api/diario/{f['id']}", cuenta=True, json=cambios)
                return {**out, "ok": True, "resultado": {k: r.get(k) for k in ("id", "nombre", "valoracion", "vuelta", "notas")}}
            raise ErrorHerramienta("Acción no válida: lista, apuntar, repasar, valorar o limites")
        if nombre == "recorridos":
            if not env.sub:
                raise ErrorHerramienta("Tus recorridos son de tu cuenta: inicia sesión en Guilda")
            acc = str(a.get("accion") or "lista").lower()
            if acc in ("lista", "totales"):
                r = await _api(env, "GET", "/api/recorridos", cuenta=True)
                return {**out, "ok": True, "resultado": {"totales": r.get("totales"), "ultimos": (r.get("recorridos") or [])[:10]}}
            from . import recorridos
            f = await asyncio.to_thread(recorridos.ultimo, env.sub, a.get("nombre"))
            if not f:
                raise ErrorHerramienta("No encuentro ese recorrido: graba uno con la app (Planificar › Rutas › Grabar)")
            out["lugar"] = f["nombre"]
            if acc == "ver":
                r = await _api(env, "GET", f"/api/recorridos/{f['id']}", cuenta=True)
                r.pop("traza", None)
                return {**out, "ok": True, "resultado": r}
            if acc in ("como_ruta", "guardar_ruta", "ruta"):
                r = await _api(env, "POST", f"/api/recorridos/{f['id']}/ruta", cuenta=True, json={"nombre": a.get("nombre_nuevo")})
                return {**out, "ok": True, "resultado": r}
            if acc == "renombrar" and a.get("nombre_nuevo"):
                r = await _api(env, "PATCH", f"/api/recorridos/{f['id']}", cuenta=True, json={"nombre": str(a["nombre_nuevo"])[:80]})
                return {**out, "ok": True, "resultado": {k: r.get(k) for k in ("id", "nombre")}}
            raise ErrorHerramienta("Acción no válida: lista, ver, como_ruta o renombrar")
        if nombre == "importar_ruta":
            if not env.sub:
                raise ErrorHerramienta("Las rutas se guardan en tu cuenta: inicia sesión en Guilda")
            if not a.get("url"):
                raise ErrorHerramienta("Necesito el enlace directo al fichero GPX, KML o TCX")
            r = await _api(env, "POST", "/api/rutas/importar", cuenta=True,
                           json={"url": str(a["url"]), "nombre": a.get("nombre"), "modo": "car" if a.get("modo") == "car" else "foot"})
            out["lugar"] = r.get("nombre")
            return {**out, "ok": True, "resultado": r}
        if nombre == "mejor_momento":
            return await _mejor_momento(env, a, out)
        if nombre == "tiempo_evento":
            p = await resolver(env, a.get("lugar"))
            hora = str(a.get("hora") or a.get("cuando") or "").strip()
            try:
                t = datetime.fromisoformat(hora.replace("Z", "+00:00"))
            except ValueError as e:
                raise ErrorHerramienta("Indica la hora en ISO 8601, p. ej. 2026-12-10T21:00") from e
            if t.tzinfo is None:                           # hora local de España si no dice zona
                from zoneinfo import ZoneInfo
                t = t.replace(tzinfo=ZoneInfo("Europe/Madrid"))
            out["lugar"] = p["name"]
            _lug(env, p)
            r = await _api(env, "GET", "/api/prevision/momento", params={"lat": p["lat"], "lon": p["lon"], "hora": t.isoformat()})
            return {**out, "ok": True, "resultado": {k: v for k, v in r.items() if k not in ("lat", "lon", "id")}}
        if nombre == "reportar":
            from . import reportes
            tipo = str(a.get("tipo") or "").strip().lower()
            if tipo not in reportes.TIPOS:
                raise ErrorHerramienta("Tipo no válido: " + ", ".join(reportes.TIPOS))
            p = await resolver(env, a.get("lugar")) if a.get("lugar") and str(a.get("lugar")).lower() not in ("aquí", "aqui") else (env.viendo or env.casa)
            if not p:
                raise ErrorHerramienta("No sé dónde estás: activa la ubicación o di el lugar")
            ob = {"tipo": tipo, "lat": round(p["lat"], 4), "lon": round(p["lon"], 4)}
            if a.get("intensidad") not in (None, ""):
                ob["intensidad"] = max(1, min(3, int(a["intensidad"])))
            if a.get("texto"):
                ob["texto"] = str(a["texto"])[:140]
            out["lugar"] = p["name"]
            out["tarjeta"] = {"tipo": "accion", "accion": "observacion", "lugar": p["name"], "observacion": ob}
            return {**out, "ok": True, "resultado": {"propuesta": {**ob, "tipo_texto": reportes.TIPOS[tipo]},
                                                     "nota": "Se le ha mostrado un botón «Enviar»; no se envía nada hasta que lo pulse. Las demás personas la verán 6 h, "
                                                             "con la posición redondeada a ~1 km y sin su nombre. Díselo así."}}
        if nombre == "activacion":
            from . import activacion
            prog = str(a.get("programa") or "todos").lower()
            prog = prog if prog in ("sota", "pota", "todos") else "todos"
            ref = str(a.get("ref") or "").strip().upper()
            if not ref and a.get("lugar") and (activacion.REF_SOTA.match(str(a["lugar"]).strip().upper()) or activacion.REF_POTA.match(str(a["lugar"]).strip().upper())):
                ref = str(a["lugar"]).strip().upper()
            buscar = str(a.get("buscar") or "").lower() in ("sí", "si", "true", "1", "yes")
            if not ref and a.get("lugar") and not buscar:
                try:
                    por_nombre = await asyncio.to_thread(activacion.por_nombre, str(a["lugar"]), 3)
                except Exception:  # noqa: BLE001
                    por_nombre = []
                if por_nombre and prog in ("todos", por_nombre[0]["programa"]):
                    ref = por_nombre[0]["ref"]
            if ref and not buscar:
                r = await _api(env, "GET", "/api/activacion", params={"ref": ref})
            else:
                p = await resolver(env, a.get("lugar"))
                out["lugar"] = p["name"]
                cerca = await _api(env, "GET", "/api/activacion/cerca", params={"lat": p["lat"], "lon": p["lon"], "km": 15 if not buscar else 30, "programa": prog})
                if buscar or not cerca.get("lugares"):
                    return {**out, "ok": True, "resultado": {"lugares": (cerca.get("lugares") or [])[:10], "cargando_sota": cerca.get("cargando_sota"),
                                                             "nota": cerca.get("nota")}}
                r = await _api(env, "GET", "/api/activacion", params={"ref": cerca["lugares"][0]["ref"]})
            lg = r.get("lugar") or {}
            out["lugar"] = f"{lg.get('ref') or ''} {lg.get('nombre') or ''}".strip()
            res = {k: r.get(k) for k in ("lugar", "veredicto", "mejor_tramo", "solar", "repetidores", "vhf", "material", "reglas", "aviso")}
            res["hoy"] = [{k: t.get(k) for k in ("desde", "total", "mejor", "campo")} for t in (r.get("hoy") or [])][:8]
            if r.get("temp_cumbre_c"):
                ts = [t for t in r["temp_cumbre_c"] if t is not None]
                res["temp_cumbre_min_max_24h"] = [min(ts), max(ts)] if ts else None
            return {**out, "ok": True, "resultado": res}
        if nombre == "precio_luz":
            r = await _api(env, "GET", "/api/energia/precios")
            px = r.get("proximas") or {}
            hs = px.get("horas") or []
            res = {"frase": px.get("frase"), "ahora": px.get("ahora"), "resumen": px.get("resumen"), "mejores_bloques": px.get("mejores_bloques"),
                   "tramos": px.get("tramos"), "horas": [{k: h.get(k) for k in ("hora", "eur_kwh", "nivel", "periodo")} for h in hs[:36]],
                   "tarifa": r.get("tarifa"), "nota": r.get("nota")}
            return {**out, "ok": True, "resultado": res}
        if nombre == "favoritos_radio":
            if str(a.get("accion") or "ver").lower().startswith("a") and a.get("emisora") and not a.get("indicativo"):
                await _api(env, "POST", "/api/radio/favoritos", cuenta=True, json={"tipo": "radio", "ref": str(a["emisora"])[:60]})
                return {**out, "ok": True, "resultado": {"guardada": a["emisora"]}}
            if str(a.get("accion") or "ver").lower().startswith("a"):
                q = str(a.get("indicativo") or "").strip()
                if not q:
                    raise ErrorHerramienta("Dime el indicativo del repetidor que quieres guardar")
                reps = await _api(env, "GET", "/api/repeaters", params={"q": q[:20], "limit": 5})
                if not reps:
                    raise ErrorHerramienta(f"No encuentro ningún repetidor «{q}»")
                await _api(env, "POST", "/api/radio/favoritos", cuenta=True, json={"tipo": "repetidor", "ref": str(reps[0]["id"]), "nombre": reps[0].get("callsign")})
                return {**out, "ok": True, "resultado": {"guardado": reps[0].get("callsign"), "freq_mhz": reps[0].get("freq_mhz")}}
            casa = env.casa or env.viendo
            r = await _api(env, "GET", "/api/radio/favoritos", cuenta=True, params={"lat": casa["lat"], "lon": casa["lon"]} if casa else None)
            return {**out, "ok": True, "resultado": r}
        if nombre == "buscar_radio":
            q = str(a.get("emisora") or a.get("radio") or a.get("consulta") or "").strip()
            if len(q) < 2:
                raise ErrorHerramienta("Dime el nombre de la radio")
            prm: dict = {"q": q[:60]}
            if a.get("lugar") or env.viendo or env.casa:
                p = await resolver(env, a.get("lugar") or (env.viendo or env.casa))
                prm |= {"lat": p["lat"], "lon": p["lon"]}
                out["lugar"] = p["name"]
            r = await _api(env, "GET", "/api/radiodifusion/buscar", params=prm)
            r["radios"] = [{**x, "fm": x["fm"][:6], "dab": x["dab"][:3]} for x in r.get("radios", [])[:4]]
            return {**out, "ok": True, "resultado": r}
        if nombre == "sintonizar_ruta":
            campos, ps, txt = await _puntos_o_ruta(env, a)
            body = {"radio": str(a.get("emisora") or a.get("radio") or "").strip()[:60] or None}
            if "ruta_id" in campos:
                body["ruta_id"] = campos["ruta_id"]
            else:
                body["coords"] = [[w["lat"], w["lon"]] for w in campos["waypoints"]]
            r = await _api(env, "POST", "/api/radiodifusion/ruta", cuenta="ruta_id" in body, json=body)
            out["lugar"] = txt
            return {**out, "ok": True, "resultado": {k: v for k, v in r.items() if k != "tramos"}}
        if nombre == "mis_propuestas":
            r = await _api(env, "GET", "/api/repetidores/propuestas/mias", cuenta=True)
            n = await _api(env, "GET", "/api/radiodifusion/nombres/mias", cuenta=True)
            return {**out, "ok": True, "resultado": {**r, "propuestas": r["propuestas"][:20], "nombres_emisoras": n["propuestas"][:20]}}
        if nombre == "revisar_propuestas":
            if a.get("id") in (None, ""):
                r = await _api(env, "GET", "/api/repetidores/propuestas/revision", cuenta=True)
                n = await _api(env, "GET", "/api/radiodifusion/nombres/revision", cuenta=True)
                return {**out, "ok": True, "resultado": {"pendientes": len(r["propuestas"]) + len(n["propuestas"]),
                                                         "propuestas": r["propuestas"][:15],
                                                         "nombres_emisoras": [{**x, "id": f"n{x['id']}"} for x in n["propuestas"][:15]]}}
            si = str(a.get("aprobar") or "").strip().lower()
            if si not in ("sí", "si", "true", "1", "no", "false", "0"):
                raise ErrorHerramienta("Dime si la apruebas o la rechazas")
            ident = str(a["id"]).strip().lower()
            ruta = (f"/api/radiodifusion/nombres/revision/{int(_num_es(ident[1:]))}" if ident.startswith("n")
                    else f"/api/repetidores/propuestas/revision/{int(_num_es(ident))}")
            r = await _api(env, "POST", ruta, cuenta=True,
                           json={"aprobar": si in ("sí", "si", "true", "1"), "nota": str(a.get("nota") or "")[:300] or None})
            return {**out, "ok": True, "resultado": r}
        if nombre == "cambios_favoritos":
            if not env.sub:
                raise ErrorHerramienta("Para ver los cambios en tus favoritos hay que iniciar sesión")
            dias = int(_num_es(a.get("dias")) or 90) if a.get("dias") else 90
            return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/radio/favoritos/cambios", cuenta=True,
                                                                params={"dias": max(1, min(400, dias))})}
        if nombre == "datos_radio":
            r = await _api(env, "GET", "/api/radiodifusion/actualizacion")
            return {**out, "ok": True, "resultado": {k: v for k, v in r.items() if k != "fuentes_datos"}}
        if nombre == "nombrar_emisora":
            if not env.sub:
                raise ErrorHerramienta("Para proponer el nombre de una emisora hay que iniciar sesión")
            nom = " ".join(str(a.get("nombre") or a.get("emisora") or "").split())
            if len(nom) < 2 or not a.get("frecuencia"):
                raise ErrorHerramienta("Dime la frecuencia y qué radio es")
            body: dict = {"mhz": _num_es(a["frecuencia"]), "nombre": nom[:40], "comentario": str(a.get("comentario") or "")[:500] or None}
            if a.get("sitio"):
                body["sitio"] = str(a["sitio"])[:40]
            else:
                p = await resolver(env, a.get("lugar") or (env.viendo or env.casa))
                body |= {"lat": p["lat"], "lon": p["lon"]}
                out["lugar"] = p["name"]
            r = await _api(env, "POST", "/api/radiodifusion/nombres", cuenta=True, json=body)
            return {**out, "ok": True, "resultado": r}
        if nombre == "proponer_repetidor":
            if not env.sub:
                raise ErrorHerramienta("Para proponer un repetidor hay que iniciar sesión")
            accion = str(a.get("accion") or "nuevo").lower()
            accion = "baja" if accion.startswith("b") else "corregir" if accion.startswith("c") else "nuevo"
            datos: dict = {}
            call = str(a.get("indicativo") or "").strip().upper()
            if call:
                datos["callsign"] = call[:12]
            for k_in, k_out in (("frecuencia", "freq_mhz"), ("subtono", "tone_hz")):
                if a.get(k_in):
                    datos[k_out] = _num_es(a[k_in])
            if a.get("desplazamiento_khz") not in (None, ""):
                datos["shift_khz"] = int(_num_es(a["desplazamiento_khz"]))
            if a.get("modo"):
                datos["mode"] = str(a["modo"]).upper().replace("DSTAR", "D-STAR")
            if a.get("localizador"):
                datos["locator"] = str(a["localizador"]).strip().upper()[:6]
            elif a.get("lugar"):
                p = await resolver(env, a["lugar"])
                datos |= {"lat": p["lat"], "lon": p["lon"], "city": p["name"][:60]}
            rid = None
            if accion != "nuevo":
                reps = await _api(env, "GET", "/api/repeaters", params={"q": call[:20], "limit": 5}) if call else []
                if not reps:
                    raise ErrorHerramienta(f"No encuentro el repetidor «{call}» para {accion}")
                rid = reps[0]["id"]
            r = await _api(env, "POST", "/api/repetidores/propuestas", cuenta=True,
                           json={"accion": accion, "repetidor": rid, "datos": datos, "comentario": str(a.get("comentario") or "")[:500] or None})
            return {**out, "ok": True, "resultado": r}
        if nombre == "radio_ruta":
            campos, ps, txt = await _puntos_o_ruta(env, a)
            body = {"modo": str(a.get("modo") or "FM")[:8]}
            if "ruta_id" in campos:
                body["ruta_id"] = campos["ruta_id"]
            else:
                body["coords"] = [[w["lat"], w["lon"]] for w in campos["waypoints"]]
            r = await _api(env, "POST", "/api/radio/ruta", cuenta="ruta_id" in body, json=body)
            out["lugar"] = txt
            return {**out, "ok": True, "resultado": {k: r.get(k) for k in ("distancia_km", "cobertura_pct", "huecos", "mejores", "sin_calcular", "nota")}}
        if nombre == "estado_servicio":
            return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/estado-servicio")}
        if nombre == "rendimiento":
            try:
                dias = min(max(int(float(a.get("dias") or 14)), 1), 90)
            except (TypeError, ValueError):
                dias = 14
            r = await _api(env, "GET", "/api/rendimiento", params={"dias": dias})
            return {**out, "ok": True, "resultado": {"frase": r.get("frase"), "rutas": (r.get("rutas") or [])[:6], "app": (r.get("app") or [])[:3]}}
        if nombre == "historico_luz":
            try:
                dias = min(max(int(float(a.get("dias") or 7)), 1), 30)
            except (TypeError, ValueError):
                dias = 7
            r = await _api(env, "GET", "/api/energia/historico", params={"dias": dias})
            res = {k: r.get(k) for k in ("frase", "frente_a_media_pct", "media_periodo_eur_kwh", "horas_baratas", "horas_caras", "media_por_hora", "n_dias", "nota")}
            res["dias"] = [{k: d.get(k) for k in ("fecha", "dia_semana", "media", "min", "max", "es_hoy", "es_futuro")} for d in r.get("dias") or []]
            return {**out, "ok": True, "resultado": res}
        if nombre == "consumo_luz":
            return {**out, "ok": True, "resultado": await _consumo_luz(env, a)}
        if nombre == "conversaciones":
            if not env.sub:
                raise ErrorHerramienta("Sin sesión no hay conversaciones guardadas")
            from . import conversaciones
            return {**out, "ok": True, "resultado": await asyncio.to_thread(conversaciones.buscar, env.sub, str(a.get("consulta") or a.get("texto") or ""), 5)}
        if nombre == "crear_alerta":
            tipo = str(a.get("tipo") or "meteo")
            if tipo == "hf" and (a.get("modo") == "banda" or a.get("banda")):
                b = str(a.get("banda") or "").replace(" ", "").lower().removesuffix("m")
                if f"{b} m" not in alertas.BANDAS_HF:
                    raise ErrorHerramienta("Banda no válida: " + ", ".join(alertas.BANDAS_HF))
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica el lugar (su QTH): la apertura depende de la luz del día allí")
                out["lugar"] = p["name"]
                al = {"tipo": "hf", "nombre": f"{b} m abierta en {p['name']}"[:80],
                      "params": {"modo": "banda", "banda": f"{b} m", "nivel": "abierta" if a.get("nivel") == "abierta" else "buena",
                                 "lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80]}}
            elif tipo == "mar":
                from . import mar_parte
                act = str(a.get("actividad") or "baño").strip().lower().replace("bano", "baño")
                if act not in mar_parte.ACTIVIDADES:
                    raise ErrorHerramienta("Actividad no válida: " + ", ".join(mar_parte.ACTIVIDADES))
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica la playa o el lugar de la costa")
                out["lugar"] = p["name"]
                al = {"tipo": "mar", "nombre": f"Buen mar para {mar_parte.ACTIVIDADES[act]['label'].lower()} en {p['name']}"[:80],
                      "params": {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80], "actividad": act}}
            elif tipo == "montana":
                var = str(a.get("variable") or "nieve").strip().lower()
                if var not in ("nieve", "cota", "viento", "aludes"):
                    raise ErrorHerramienta("Variable no válida para montaña: nieve, cota, viento o aludes")
                try:
                    umbral = _num_es(a.get("umbral") if a.get("umbral") not in (None, "") else {"nieve": 10, "cota": 1500, "viento": 70, "aludes": 3}[var])
                except ValueError as e:
                    raise ErrorHerramienta("Umbral no válido") from e
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica la cumbre o la zona de montaña")
                out["lugar"] = p["name"]
                prm = {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80], "variable": var, "umbral": umbral}
                if a.get("altitud") not in (None, ""):
                    try:
                        prm["altitud"] = _num_es(a["altitud"])
                    except ValueError as e:
                        raise ErrorHerramienta("Altitud no válida (en metros)") from e
                txt = {"nieve": f"Nieve ≥ {umbral:g} cm", "cota": f"Cota de nieve ≤ {umbral:g} m", "viento": f"Rachas ≥ {umbral:g} km/h", "aludes": f"Aludes ≥ {umbral:g}"}[var]
                al = {"tipo": "montana", "nombre": f"{txt} en {p['name']}"[:80], "params": prm}
            elif tipo == "luz":
                modo = str(a.get("modo") or "barata").strip().lower().replace("ñ", "n")
                if modo not in ("barata", "umbral", "manana"):
                    raise ErrorHerramienta("Modo no válido para la luz: barata, umbral o manana")
                prm = {"modo": modo}
                try:
                    if modo == "umbral":
                        u = _num_es(a.get("umbral") if a.get("umbral") not in (None, "") else 0.1)
                        prm["umbral"] = u / 1000 if u >= 50 else u / 100 if u > 1 else u    # «120 €/MWh» o «10 céntimos» → €/kWh
                    if a.get("duracion_h") not in (None, ""):
                        prm["duracion_h"] = int(round(_num_es(a["duracion_h"])))
                except ValueError as e:
                    raise ErrorHerramienta("Número no válido") from e
                txt = {"barata": f"Empieza la luz más barata ({prm.get('duracion_h', 2)} h)",
                       "umbral": f"Luz a ≤ {prm.get('umbral', 0.1):.3f} €/kWh".replace(".", ","), "manana": "Precios de la luz de mañana"}[modo]
                al = {"tipo": "luz", "nombre": txt[:80], "params": prm}
            elif tipo == "parte":
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica el lugar del parte")
                out["lugar"] = p["name"]
                try:
                    hora = min(max(int(float(a.get("hora") or 7)), 0), 23)
                except (TypeError, ValueError):
                    hora = 7
                si = lambda v, d: d if v in (None, "") else str(v).strip().lower() in ("sí", "si", "true", "1", "yes")  # noqa: E731
                prm = {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80], "hora": hora,
                       "actividades": si(a.get("actividades"), True), "luz": si(a.get("luz"), False)}
                al = {"tipo": "parte", "nombre": f"Parte del día en {p['name']}"[:80], "params": prm}
            elif tipo == "energia":
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica el lugar de la casa")
                out["lugar"] = p["name"]
                prm = {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80]}
                for k in ("kwp", "consumo_kwh", "duracion_h", "inclinacion", "orientacion"):
                    if a.get(k) not in (None, ""):
                        try:
                            prm[k] = float(str(a[k]).replace(",", "."))
                        except ValueError as e:
                            raise ErrorHerramienta(f"Valor no válido para {k}") from e
                if "duracion_h" in prm:
                    prm["duracion_h"] = int(round(prm["duracion_h"]))
                al = {"tipo": "energia", "nombre": f"Mejores horas de luz en {p['name']}"[:80], "params": prm}
            elif tipo == "es":
                banda = str(a.get("banda") or "6m").replace(" ", "").lower()
                if banda not in ("6m", "4m", "2m"):
                    raise ErrorHerramienta("Banda no válida para esporádica E: 6m, 4m o 2m")
                p = await resolver(env, a.get("lugar")) if a.get("lugar") else (env.casa or env.viendo)
                if not p:
                    raise ErrorHerramienta("Indica el lugar (su QTH): la Es se mira en el salto desde allí")
                out["lugar"] = p["name"]
                al = {"tipo": "es", "nombre": f"Es en {banda} desde {p['name']}"[:80],
                      "params": {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80], "banda": banda}}
            elif tipo == "hf":
                modo = "tormenta" if a.get("modo") == "tormenta" or a.get("kp") else "mejora"
                prm: dict = {"modo": modo}
                if modo == "tormenta" and a.get("kp"):
                    try:
                        prm["kp_min"] = max(1.0, min(9.0, float(a["kp"])))
                    except (TypeError, ValueError) as e:
                        raise ErrorHerramienta("Kp no válido (1-9)") from e
                nom = ("tormenta geomagnética" + (f" (Kp ≥ {prm['kp_min']:g})" if "kp_min" in prm else "")) if modo == "tormenta" else "buenas condiciones"
                al = {"tipo": "hf", "nombre": "HF: " + nom, "params": prm}
            else:
                var = str(a.get("variable") or "")
                if var not in alertas.VARIABLES_METEO:
                    raise ErrorHerramienta("Variable no válida: " + ", ".join(alertas.VARIABLES_METEO))
                try:
                    umbral = float(a.get("umbral"))
                except (TypeError, ValueError) as e:
                    raise ErrorHerramienta("Falta el umbral (km/h, mm, m o nivel 1-3)") from e
                p = await resolver(env, a.get("lugar"))
                out["lugar"] = p["name"]
                _lug(env, p)
                unidad = "" if var == "aviso" else alertas.VARIABLES_METEO[var][1]
                signo = "≤" if var in alertas.POR_DEBAJO else "≥"
                al = {"tipo": "meteo", "nombre": f"{var.capitalize()} {signo} {umbral:g} {unidad} en {p['name']}".replace("  ", " ")[:80],
                      "params": {"lat": round(p["lat"], 4), "lon": round(p["lon"], 4), "nombre": p["name"][:80], "variable": var, "umbral": umbral}}
            out["tarjeta"] = {"tipo": "accion", "accion": "alerta", "lugar": al["nombre"], "alerta": al}
            return {**out, "ok": True, "resultado": {"propuesta": al["nombre"], "nota": "Se le ha mostrado un botón de confirmación; la alerta llega como notificación "
                                                                                     "si tiene las notificaciones activadas. No se crea nada hasta que lo pulse. Díselo así."}}
        # resto: un solo lugar
        q = a.get("lugar") or a.get("consulta") or a.get("locator")
        if nombre == "locator" and re.fullmatch(r"[A-Ra-r]{2}\d\d([A-Xa-x]{2})?", str(q or "").strip()):
            return {**out, "ok": True, "resultado": await _api(env, "GET", "/api/locator", params={"loc": str(q).strip()})}
        p = await resolver(env, q)
        out["lugar"] = p["name"]
        c = {"lat": p["lat"], "lon": p["lon"]}
        out["lugar_ref"] = _lug(env, p)
        if nombre == "clima":
            if a.get("fecha"):
                r = await _api(env, "GET", "/api/clima/dia", params={**c, "fecha": str(a["fecha"]).strip()[:10]})
            else:
                r = await _api(env, "GET", "/api/clima/anomalia", params=c)
                if not r.get("pendiente"):
                    r = {k: r.get(k) for k in ("frase", "hoy", "proximos", "ultimos_30", "mes", "anio", "racha_seca_dias", "normales_mes", "periodo", "nota")}
            return {**out, "ok": True, "resultado": {"lugar": p["name"], **r}}
        if nombre == "montana":
            prm = dict(c)
            if a.get("altitud") not in (None, ""):
                try:
                    prm["altitud"] = min(9000.0, max(0.0, _num_es(a["altitud"])))
                except ValueError as e:
                    raise ErrorHerramienta("Altitud no válida (en metros)") from e
            r = await _api(env, "GET", "/api/montana", params=prm)
            al = r.get("aludes") or {}
            res = {"lugar": p["name"], "frase": r["frase"], "altitud_m": r["altitud_m"], "altitud_del_modelo": r["altitud_del_modelo"], "dias": r["dias"],
                   "ventanas": r["ventanas"], "nieve_72h_cm": r["nieve_72h_cm"], "nieve_suelo_cm": r["nieve_suelo_cm"],
                   "ahora": {k: (r.get("ahora") or {}).get(k) for k in ("temp_c", "sensacion_c", "isoterma_m", "viento_kmh", "racha_kmh", "viento_dir", "nivel", "motivos")},
                   "aludes": {k: al.get(k) for k in ("zona", "nivel", "nivel_texto", "nota")} | {"texto": (al.get("texto") or "")[:1200] or None}, "nota": r["nota"]}
            return {**out, "ok": True, "resultado": res}
        if nombre == "energia":
            inst: dict = {}
            for k, lo_, hi_ in (("kwp", 0, 100), ("inclinacion", 0, 90), ("orientacion", 0, 359), ("consumo_kwh", 0.1, 60), ("duracion_h", 1, 8)):
                if a.get(k) not in (None, ""):
                    try:
                        inst[k] = min(hi_, max(lo_, float(str(a[k]).replace(",", "."))))
                    except ValueError as e:
                        raise ErrorHerramienta(f"Valor no válido para {k}") from e
            if "duracion_h" in inst:
                inst["duracion_h"] = int(round(inst["duracion_h"]))
            if a.get("accion") == "guardar":
                if "kwp" not in inst:
                    raise ErrorHerramienta("Dime cuántos kWp tienen tus placas")
                r = await _api(env, "PUT", "/api/energia/instalacion", cuenta=True, json={**inst, **c, "nombre": p["name"][:80]})
                return {**out, "ok": True, "resultado": {"guardada": r["instalacion"]}}
            if "kwp" not in inst and env.sub:
                try:
                    r = await _api(env, "GET", "/api/energia/mia", cuenta=True, params={**c, **{k: inst[k] for k in ("consumo_kwh", "duracion_h") if k in inst}})
                except ErrorHerramienta:
                    r = None
            else:
                r = None
            if r is None:
                r = await _api(env, "GET", "/api/energia", params={**c, **inst})
            res = {k: r.get(k) for k in ("frase", "ventanas", "produccion_por_dia_kwh", "precio", "instalacion", "nota")}
            return {**out, "ok": True, "resultado": {"lugar": p["name"], **res}}
        if nombre == "vhf":
            banda = str(a.get("banda") or "6m").replace(" ", "").lower()
            if banda not in ("6m", "4m", "2m"):
                raise ErrorHerramienta("Banda no válida: 6m, 4m o 2m")
            es, tr = await asyncio.gather(_api(env, "GET", "/api/radio/es", params={**c, "banda": banda}),
                                          _api(env, "GET", "/api/radio/tropo", params=c), return_exceptions=True)
            r: dict = {"lugar": p["name"]}
            if not isinstance(es, Exception):
                r["esporadica_e"] = {k: es.get(k) for k in ("banda", "estado", "frase", "muf_estimada_mhz", "posible_2m", "cerca_de_ti", "spots_es", "nota")}
                r["esporadica_e"]["nubes"] = [{k: n[k] for k in ("locator", "dist_km", "rumbo_texto", "alcanzable", "spots", "alcance")} for n in (es.get("nubes") or [])[:5]]
            if not isinstance(tr, Exception):
                r["tropo"] = {"frase": tr.get("frase"), "mejor": tr.get("mejor"),
                              "por_rumbo": {d["rumbo_texto"]: (d.get("peor_24h") or {}).get("cat") for d in tr.get("direcciones") or []}}
            if len(r) == 1:
                raise ErrorHerramienta("Fuentes de VHF no disponibles ahora")
            return {**out, "ok": True, "resultado": r}
        if nombre == "parte_mar":
            act = str(a.get("actividad") or "baño").strip().lower()
            r = await _api(env, "GET", "/api/mar/parte", params={**c, "actividad": act})
            if not r.get("hay_mar"):
                return {**out, "ok": True, "resultado": {"hay_mar": False, "nota": r.get("nota")}}
            ah = r.get("ahora") or {}
            r = {"lugar": p["name"], "actividad": r["nombre"], "frase": r["frase"], "bandera_ahora": r["bandera_ahora"], "agua_c": r["agua_c"],
                 "ahora": {k: ah.get(k) for k in ("ola_m", "periodo_s", "viento_kmh", "racha_kmh", "viento_dir", "terral", "nivel", "motivos")},
                 "ventanas": r["ventanas"][:4], "mareas": r["mareas"], "orientacion": r["orientacion"]["texto"], "nota": r["nota"]}
            return {**out, "ok": True, "resultado": r}
        if nombre == "prevision":
            d, ah = await asyncio.gather(_api(env, "GET", "/api/forecast", params=c), _api(env, "GET", "/api/ahora", params=c), return_exceptions=True)
            if isinstance(d, BaseException):
                raise d
            r = {"lugar": p["name"], "datos": ai.ai_view(d["datos"], 12)}
            if d.get("datos_guardados"):
                r["datos_guardados"] = {**d["datos_guardados"], "nota": "Previsión de datos guardados, no recién calculada: díselo y cuánto tiene."}
            out["tarjeta"] = tarjeta_prevision(p, d["datos"])
            act = None if isinstance(ah, BaseException) else (ah or {}).get("actual")
            if act and act.get("temp_c") is not None:
                # «qué tiempo hace ahora»: el de este momento (ajustado a estaciones), no el del primer tramo de 3 h de la previsión
                r["ahora_mismo"] = {k: act.get(k) for k in ("temp_c", "sensacion_c", "humedad_pct", "viento_kmh", "racha_kmh", "fuente", "nota")}
                if out["tarjeta"]:
                    out["tarjeta"]["ahora"] |= {"temp": act["temp_c"], "fuente": act.get("fuente"), "nota": act.get("nota")}
        elif nombre == "avisos":
            r = await _api(env, "GET", "/api/avisos", params=c)
        elif nombre == "prediccion_oficial":
            r = await _api(env, "GET", "/api/oficial", params=c)
            if not r.get("disponible"):
                a2 = await _api(env, "GET", "/api/oficial/aemet", params=c)
                if a2.get("disponible"):
                    r = {"fuente": "AEMET", **{k: a2.get(k) for k in ("municipio", "dias", "comparacion", "coinciden_dias", "dias_comparados", "enlace", "nota")}}
                else:
                    r = {"disponible": False, "motivo": r.get("motivo"), "nota": "Sin predicción oficial (Meteocat ni AEMET) aquí ahora; usa la de los modelos y dilo."}
        elif nombre == "aire":
            r = await _api(env, "GET", "/api/air", params=c)
        elif nombre == "mar":
            r = await _api(env, "GET", "/api/mar", params=c)
            out["tarjeta"] = tarjeta_mar(p, r)
        elif nombre == "actividad":
            r = await _api(env, "GET", "/api/activity", params={**c, "activity": str(a.get("actividad") or "")})
        elif nombre == "observaciones":
            km = min(max(float(a.get("km") or 40), 1), 150)
            r = {"estaciones": await _api(env, "GET", "/api/observations", params={**c, "km": km})}
            try:
                from . import reportes
                gente = await asyncio.to_thread(reportes.cerca, c["lat"], c["lon"], min(km, 50), reportes.VISIBLE_H, env.sub, 12)
                r["de_personas"] = [{k: x[k] for k in ("tipo_texto", "intensidad", "texto", "hace_min", "dist_km")} for x in gente]
                r["resumen_personas"] = reportes.resumen(gente)
            except Exception as e:  # noqa: BLE001  (sin BD siguen las estaciones)
                log.warning("observaciones de personas: %s", e)
        elif nombre == "propagacion":
            r = await _api(env, "GET", "/api/propagation", params=c)
        elif nombre == "repetidores":
            prm = {**c, "km": min(max(float(a.get("km") or 50), 1), 300), "limit": 10}
            if a.get("banda"):
                prm["band"] = str(a["banda"])
            if a.get("modo"):
                prm["mode"] = str(a["modo"])
            r = [{k: x.get(k) for k in ("name", "callsign", "band", "freq_mhz", "shift_khz", "tone_hz", "mode", "network", "dist_km")}
                 for x in await _api(env, "GET", "/api/repeaters/near", params=prm)]
        elif nombre == "cobertura_radio":
            prm = {**c, "modo": str(a.get("modo") or "DMR")[:8]}
            if a.get("banda"):
                prm["banda"] = str(a["banda"])[:6]
            r = await _api(env, "GET", "/api/radio/cobertura/punto", params=prm)
            r = {**r, "cubren": (r.get("cubren") or [])[:12]}
        elif nombre == "parte_del_dia":
            luz = str(a.get("luz") or "").strip().lower() in ("sí", "si", "true", "1", "yes")
            r = await _api(env, "GET", "/api/parte-del-dia", params={**c, "luz": luz})
        elif nombre == "paquete_zona":
            try:
                km = min(max(float(a.get("radio_km") or 30), 5), 80)
            except (TypeError, ValueError):
                km = 30
            r = await _api(env, "POST", "/api/paquete-zona", json={**c, "radio_km": km})
            r = {"resumen": r.get("resumen"), "repetidores": (r.get("repetidores") or [])[:8], "fm": ((r.get("fm") or {}).get("frecuencias") or [])[:10],
                 "dab": (r.get("dab") or {}).get("bloques"), "errores": r.get("errores")}
        elif nombre == "panorama_hoy":
            r = await _api(env, "POST", "/api/inicio", json={"casa": {"id": "casa", **c}, "ajustes": False, "ia": False})
            casa = r.get("casa") or {}
            r = {"prevision": (casa.get("prevision") or {}).get("pronostico"), "avisos": casa.get("avisos"),
                 "astro": {k: (casa.get("astro") or {}).get(k) for k in ("orto", "ocaso", "horas_de_luz")},
                 "mar": casa.get("mar") if (casa.get("mar") or {}).get("disponible", True) else None,
                 "actividades": {a: ((v or {}).get("ventanas") or [None])[0] for a, v in (casa.get("actividades") or {}).items()},
                 "errores": r.get("errores")}
        elif nombre == "al_volante":
            prm = dict(c)
            if a.get("radio"):
                prm["radio"] = str(a["radio"])[:60]
            r = await _api(env, "GET", "/api/coche/resumen", params=prm)
            r = {k: r.get(k) for k in ("frase", "nivel", "radio", "actualizado")}
        elif nombre == "salida_directo":
            prm = dict(c)
            h = str(a.get("hasta") or "").strip()
            if re.fullmatch(r"\d{1,2}:\d{2}", h):
                from zoneinfo import ZoneInfo
                loc = datetime.now(ZoneInfo("Europe/Madrid"))
                hh, mm = map(int, h.split(":"))
                t = loc.replace(hour=hh % 24, minute=mm % 60, second=0, microsecond=0)
                if t < loc:
                    t += timedelta(days=1)
                prm["hasta"] = t.isoformat()
            r = await _api(env, "GET", "/api/salida/directo", params=prm)
        elif nombre == "radio_fm":
            prm = dict(c)
            if a.get("mhz"):
                prm["mhz"] = str(_num_es(a["mhz"]))
            r = await _api(env, "GET", "/api/radiodifusion/punto", params=prm)
            r = {**r, "llegan": [{k: x.get(k) for k in ("nombre", "pais", "dist_km", "emisoras", "n_fm")} for x in (r.get("llegan") or [])[:8]],
                 "cercanos": [{k: x.get(k) for k in ("nombre", "pais", "dist_km", "n_fm", "n_dab")} for x in (r.get("cercanos") or [])[:6]],
                 "frecuencias": (r.get("frecuencias") or [])[:40], "probables": (r.get("probables") or [])[:20]}
        elif nombre == "radio_dab":
            r = await _api(env, "GET", "/api/radiodifusion/dab", params=c)
        elif nombre == "memorias_radio":
            prm = {**c, "km": min(max(float(_num_es(a.get("km") or 30)), 1), 150), "modo": str(a.get("modo") or "FM")[:8], "formato": "json"}
            if a.get("banda"):
                prm["banda"] = str(a["banda"])[:6]
            r = await _api(env, "GET", "/api/radio/memorias", params=prm)
            r = {**r, "repetidores": r["repetidores"][:30], "nota": r.get("nota", "") + " En la app (Radio → Repetidores → Memorias) se descargan en CSV de CHIRP."}
        elif nombre == "memorias_fm":
            prm = {**c, "formato": "json"}
            em = str(a.get("emisoras") or a.get("emisora") or "").strip()
            if em:
                prm["radios"] = em[:600]
            fav = str(a.get("favoritas") or "").strip().lower() in ("sí", "si", "true", "1")
            if fav:
                prm["favoritas"] = "true"
            r = await _api(env, "GET", "/api/radiodifusion/memorias", cuenta=fav, params=prm)
            r = {**r, "frecuencias": r["frecuencias"][:40],
                 "nota": r.get("nota", "") + " En la app (Radio → FM · DAB+ → Exportar) se descargan en CSV de CHIRP."}
        elif nombre == "satelites":
            r = await _api(env, "GET", "/api/satellites/passes", params={**c, "hours": min(max(float(a.get("horas") or 24), 1), 48)})
            out["tarjeta"] = tarjeta_satelites(p, r)
        elif nombre == "avisar_paso":
            r = await _api(env, "GET", "/api/satellites/passes", params={**c, "hours": 48})
            want = str(a.get("satelite") or "").strip().lower()
            limite = (datetime.now(timezone.utc) + timedelta(minutes=6)).isoformat()
            pasos = [x for x in r.get("pasos") or [] if x["aos"] > limite and (not want or want in x["satelite"].lower())]
            if not pasos:
                raise ErrorHerramienta("No hay pasos próximos de ese satélite sobre ese lugar")
            x = pasos[0]
            out["tarjeta"] = {"tipo": "accion", "accion": "paso", "lugar": p["name"], "paso": {k: x.get(k) for k in ("satelite", "aos", "aos_az", "max_el", "duracion_s")}}
            r = {"propuesta": out["tarjeta"]["paso"], "nota": "Se le ha mostrado un botón de confirmación; el aviso solo suena con la pestaña abierta. Díselo así."}
        elif nombre == "astro":
            r = await _api(env, "GET", "/api/astro", params=c)
        elif nombre == "portatil":
            r = await _api(env, "GET", "/api/portable", params=c)
        elif nombre == "ventanas_radio":
            r = await _api(env, "GET", "/api/radio/ventanas", params={**c, "modo": "portatil" if a.get("modo") == "portatil" else "fijo"})
        elif nombre == "locator":
            r = await _api(env, "GET", "/api/locator", params=c)
        elif nombre == "probabilidades":
            e = await _api(env, "GET", "/api/ensemble", params=c)
            if not e.get("disponible"):
                r = {"disponible": False, "nota": "Los conjuntos no están disponibles ahora; usa la previsión normal y dilo."}
            else:
                r = {"miembros": e.get("miembros"), "dias": e.get("dias"), "tramos_24h": (e.get("pasos") or [])[:8], "metodo": e.get("metodo")}
                out["tarjeta"] = {"tipo": "probabilidad", "lugar": p["name"], "lat": round(p["lat"], 4), "lon": round(p["lon"], 4),
                                  "dias": [{"fecha": d["fecha"], "p_1": (d.get("lluvia") or {}).get("p_1"), "p_10": (d.get("lluvia") or {}).get("p_10"),
                                            "tmax": d.get("tmax"), "tmin": d.get("tmin")} for d in (e.get("dias") or [])[:5]], "miembros": e.get("miembros")}
        elif nombre == "proximas_horas":
            r = await _api(env, "GET", "/api/ahora", params=c)
        elif nombre == "acierto_modelos":
            r = await _api(env, "GET", "/api/precision", params=c)
            f = await _api(env, "GET", "/api/forecast", params=c)
            pp = (f.get("datos") or {}).get("postproceso")
            if pp:
                r["postproceso"] = {k: pp.get(k) for k in ("aplicado", "pausado", "control")}
        elif nombre == "fiabilidad":
            fi, of = await asyncio.gather(_api(env, "GET", "/api/fiabilidad", params=c), _api(env, "GET", "/api/oficial/aemet", params=c), return_exceptions=True)
            r = {}
            if not isinstance(fi, Exception):
                r["fiabilidad"] = {k: fi.get(k) for k in ("disponible", "motivo", "lugar", "distancia_km", "frase", "temperatura", "viento", "lluvia",
                                                          "mejor_modelo", "probabilidad_lluvia") if k in fi}
            if not isinstance(of, Exception):
                r["oficial_aemet"] = ({k: of.get(k) for k in ("municipio", "comparacion", "coinciden_dias", "dias_comparados", "enlace")}
                                      | {"dias": (of.get("dias") or [])[:5]}) if of.get("disponible") else {"disponible": False, "motivo": of.get("motivo")}
            if not r:
                raise ErrorHerramienta("No se ha podido consultar la fiabilidad ahora")
        elif nombre == "aprs_cerca":
            r = await _api(env, "GET", "/api/aprs", params={**c, "km": min(max(float(a.get("km") or 30), 1), 150)})
            r = {"estaciones": [{k: x.get(k) for k in ("indicativo", "tipo", "dist_km", "comentario", "hace_min", "velocidad_kmh", "altitud_m")} for x in (r.get("estaciones") or [])[:12]]}
        elif nombre in ("guardar_lugar", "usar_como_mi_ubicacion"):
            out["tarjeta"] = {"tipo": "accion", "accion": "favorito" if nombre == "guardar_lugar" else "ubicacion", "lugar": p["name"], "lat": round(p["lat"], 4), "lon": round(p["lon"], 4)}
            r = {"propuesta": p["name"], "nota": "Se le ha mostrado un botón de confirmación; no se guarda nada hasta que lo pulse. Díselo así."}
        else:
            raise ErrorHerramienta("Herramienta desconocida")
        return {**out, "ok": True, "resultado": r}
    except ErrorHerramienta as e:
        return {**out, "ok": False, "error": str(e)}
    except (httpx.HTTPError, ValueError, TypeError, KeyError) as e:
        log.warning("herramienta %s: %s", nombre, e)
        return {**out, "ok": False, "error": f"No se pudo obtener: {type(e).__name__}"}


async def ejecutar_todas(env: Entorno, llamadas: list[dict]) -> list[dict]:
    return await asyncio.gather(*(ejecutar(env, c["name"], c["args"]) for c in llamadas))


def respuesta_para_modelo(llamadas: list[dict], res: list[dict], ultima: bool) -> str:
    partes = []
    for c, r in zip(llamadas, res):
        cab = f"[{c['name']} {json.dumps(c['args'], ensure_ascii=False)}]"
        partes.append(cab + " " + (texto(r["resultado"]) if r["ok"] else f"ERROR: {r['error']}"))
    fin = ("Responde ya a la persona con estos datos; no puedes llamar más herramientas." if ultima
           else "Si ya tienes lo necesario responde a la persona sin más llamadas; si no, pide otra herramienta.")
    return "Resultados de las herramientas:\n" + "\n".join(partes) + "\n\n" + fin


ETIQUETAS = {"buscar_lugar": "Búsqueda de lugar", "prevision": "Previsión de modelos", "avisos": "Avisos oficiales", "prediccion_oficial": "Predicción oficial", "aire": "Calidad del aire",
             "mar": "Estado del mar", "comparar": "Comparación", "actividad": "Ventanas de actividad", "ruta": "Ruta con meteo",
             "observaciones": "Estaciones cercanas", "propagacion": "Propagación VHF", "condiciones_hf": "Condiciones HF", "repetidores": "Repetidores", "cobertura_radio": "Cobertura de repetidores", "radio_fm": "Radio FM", "estado_servicio": "Estado del servicio", "salida_directo": "Salida en directo", "al_volante": "Al volante", "rendimiento": "Rendimiento", "panorama_hoy": "Panorama de hoy", "parte_del_dia": "Parte del día", "paquete_zona": "Paquete sin conexión", "memorias_radio": "Memorias de radio", "radio_ruta": "Radio por el camino", "favoritos_radio": "Favoritos de radio", "buscar_radio": "Buscar radio", "sintonizar_ruta": "Sintoniza por el camino", "proponer_repetidor": "Proponer repetidor", "memorias_fm": "Radios FM para la emisora", "mis_propuestas": "Mis propuestas", "nombrar_emisora": "Nombrar emisora", "datos_radio": "Datos de radio", "cambios_favoritos": "Cambios en tus radios", "revisar_propuestas": "Revisar propuestas", "radio_dab": "Radio DAB+", "repetidor_bm": "BrandMeister", "enlace_radio": "Perfil de enlace", "calculadora_radio": "Calculadora de radio",
             "satelites": "Pasos de satélite", "astro": "Sol y luna", "portatil": "Operación portátil", "ventanas_radio": "Ventanas de radio",
             "locator": "Locator", "anotar_qso": "Anotar contacto", "probabilidades": "Probabilidades (conjuntos)",
             "proximas_horas": "Próximas 3 horas", "acierto_modelos": "Acierto de los modelos", "cluster_dx": "Clúster DX", "aprs_cerca": "APRS cercano",
             "planificar_salida": "Planificador de salidas", "parte_salida": "Parte de salida", "reportar": "Enviar observación", "tiempo_evento": "El tiempo a esa hora", "mejor_momento": "Tu mejor momento", "parte_mar": "Parte de mar", "vhf": "VHF ahora", "energia": "Energía en casa", "precio_luz": "Precio de la luz", "consumo_luz": "Consumo de luz", "historico_luz": "Histórico de la luz", "montana": "Parte de montaña", "fiabilidad": "Cuánto fiarse", "clima": "¿Es normal?", "activacion": "Activación SOTA/POTA", "diario_salidas": "Diario de salidas", "recorridos": "Tus recorridos", "importar_ruta": "Importar ruta", "crear_alerta": "Crear alerta", "avisar_paso": "Aviso de paso", "recordar": "Recordar preferencia", "guardar_lugar": "Guardar lugar", "usar_como_mi_ubicacion": "Mi ubicación"}


def resumen_uso(res: list[dict]) -> list[dict]:
    return [{"nombre": r["nombre"], "etiqueta": ETIQUETAS.get(r["nombre"], r["nombre"]), "lugar": r.get("lugar"), "ok": r["ok"],
             **({"error": r["error"]} if not r["ok"] else {})} for r in res]
