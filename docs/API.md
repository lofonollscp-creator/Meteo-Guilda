# API de Meteo Guilda · Radio Guilda

Esquema OpenAPI completo: `/api/openapi.json`. Respuestas en JSON. Los límites por IP devuelven `429`.
Las mismas funciones están disponibles como herramientas del [servidor MCP](../backend/meteoguilda/mcp_server.py); la correspondencia completa está en [MAPA-FUNCIONES.md](MAPA-FUNCIONES.md).
Toda la API exige la sesión de Guilda Work (cookie) salvo `/api/health`, los metadatos OAuth y `/mcp` (token OAuth).
Idioma: con `Accept-Language: en` (o `?idioma=en`), los textos redactados por reglas (motivos y niveles de riesgo, equipo, notas y métodos) de `/api/forecast`, `/api/route`, `/api/salidas`, `/api/precision` y `/api/verificacion/*` salen en inglés; los niveles y colores no cambian. Sin cabecera, en español. Con el mismo criterio salen en inglés los mensajes de error (`detail`) y la lectura de IA de `/api/forecast/ai` (caché aparte por idioma).

## Meteo
| Método y ruta | Descripción |
|---|---|
| `GET /api/places` | Los 6 lugares principales con instantánea |
| `GET /api/search?q=` | Buscar cualquier lugar (coordenadas y altitud) |
| `GET /api/forecast?place=slug` o `?lat=&lon=&name=` (`&refresh=1`) | Datos de 8 modelos (`por_modelo`), observaciones y resumen por reglas, **al instante** (sin esperar a la IA) |
| `GET /api/forecast/ai?place=` o `?lat=&lon=` (`&solo_cache=1`) | Lectura redactada por la IA de tu cuenta. **Solo se genera si se pide** (gasta tokens); con `solo_cache=1` devuelve la vigente o `{"origen":"pendiente"}` |
| `GET /api/activities` · `GET /api/activity?activity=&lat=&lon=&min_score=` | Actividades y sus mejores ventanas (puntuación 0-100 por tramos de 3 h) |
| `GET /api/cuota` | Uso de Open-Meteo (peticiones por minuto, hora y día frente al límite gratuito) y si hay freno por 429 |
| `GET /api/compare?pts=lat,lon,nombre;...` | Compara 2-4 lugares: cifras de 48 h, series y veredicto |
| `GET /api/me/ai-status` | Estado de los modelos gratuitos de la IA (disponible / en pausa y minutos que faltan); requiere sesión |
| `GET /api/mar?lat=&lon=` | Estado del mar: oleaje, mar de fondo, periodo y agua, ahora y 48 h (`hay_mar=false` tierra adentro) |
| `GET /api/air?lat=&lon=` | Calidad del aire (EAQI), UV y polen: ahora, máximo de hoy y 24 h |
| `GET /api/reverse?lat=&lon=` | Nombre del sitio (municipio, comarca, región) y locator |
| `GET /api/raw?lat=&lon=` | Datos crudos de modelos y balizas, sin texto de IA |
| `GET /api/snapshot?pts=lat,lon;lat,lon` | Instantánea de hasta 15 puntos |
| `GET /api/stations?south=&west=&north=&east=` | Estaciones APRS con calidad |
| `GET /api/observations?lat=&lon=&km=` | Estaciones cercanas a un punto |
| `POST /api/route` | Ruta (a pie/coche/GPX) con meteo a la hora de paso, riesgo y ventanas; `salida_por_tramos` trae el semáforo por tramos (perfil monte o carretera) y el equipo sugerido |
| `POST /api/salidas` | Planificador de salidas: `{perfil: monte\|carretera\|mar, ruta_id? \| waypoints, depart?, nudos?}` → semáforo por tramo con motivos, tramos críticos, mejor ventana (36 h) y equipo sugerido. Reglas, no IA |
| `GET /api/astro?lat=&lon=` | Sol (orto, ocaso, crepúsculos) y Luna |

## Radio
| Método y ruta | Descripción |
|---|---|
| `GET /api/repeaters?bbox=&band=&mode=&q=&limit=` | Repetidores (FM, DMR, D-STAR, C4FM) |
| `GET /api/repeaters/near?lat=&lon=&km=&mode=&band=` | Repetidores cercanos y si cubren el punto |
| `GET /api/repeaters/{id}` · `POST /api/repeaters/{id}/coverage` | Ficha y cálculo de cobertura estimada |
| `GET /api/repeaters/stats` | Resumen del catálogo |
| `GET /api/propagation?lat=&lon=` | Propagación troposférica 72 h |
| `GET /api/solar` | Kp y flujo solar (NOAA) |
| `GET /api/satellites` · `GET /api/satellites/passes?lat=&lon=&hours=&min_el=&sats=` | Satélites y sus pasos |
| `GET /api/portable?lat=&lon=` | Mejores ventanas para operar en portátil |
| `GET /api/aprs?bbox=sur,oeste,norte,este` o `?lat=&lon=&km=` (`&max_age_min=60`) | Estaciones APRS recientes (última posición: tipo, velocidad, rumbo, altitud, comentario). Zona: 60 km alrededor de los lugares principales; se guarda 24 h |
| `GET /api/dxcluster?banda=&modo=&continente=&buscar=&limite=` | Spots del clúster DX (HamQTH; reserva DX Summit). Una descarga compartida cada 2 min como mucho |
| `GET /api/avisos?lat=&lon=` | Avisos oficiales vigentes (AEMET) del punto + enlaces; requiere `AEMET_API_KEY` para los avisos |
| `GET /api/precision?lat=&lon=&dias=` | Qué modelo acierta más la temperatura a 24 h en un lugar extra verificado a ≤ 5 km o, si no, en el lugar principal más cercano (≤ 60 km), frente a estaciones XEMA/METAR; vacío hasta reunir ≥ 8 comparaciones por modelo |
| `GET /api/verificacion/metricas?lugar=&lead=24` | Acierto de cada modelo en **temperatura (°C), viento medio (m/s) y lluvia (mm/h)** frente a estaciones oficiales (XEMA/METAR; lluvia solo XEMA) y balizas APRS a ≤ 25 km, en las ventanas `24h`, `7d` y `30d`. Por modelo: `n`, `mae` (error medio sin signo), `sesgo` (previsto − medido) y, en lluvia, `acierto_lluvia_pct` (llueve/no llueve con umbral 0,2 mm). `lugar`: slug de un lugar principal o clave `x:…` de uno de **tus** lugares extra (404 si no es tuyo); sin él, todos los principales juntos. `lead` 12 o 24. Mínimo 3 comparaciones por modelo y ventana; caché de 5 min; solo lee la base de datos. Respuesta: `{lugares, lead_h, minimo_n, unidades, ventanas: {24h|7d|30d: {temperatura|viento|lluvia: {oficial|aprs: [ … ]}}}, mejor, metodo}` |
| `GET /api/verificacion/informe?mes=AAAA-MM` | Informe mensual por lugar (principales y los tuyos): ranking a 24 y 12 h, sesgo, % a ±2 °C, ganador y mes anterior; solo lee la base de datos |
| `GET\|PUT /api/verificacion/mis-lugares` | Tus lugares extra a verificar (0-5; tope global de 40). Se consultan una vez cada 6 h y solo si la cuota diaria de Open-Meteo va por debajo del 60 % |
| `GET /api/push/config` · `PUT\|DELETE /api/push/suscripcion` · `POST /api/push/estado\|paso\|prueba` | Notificaciones push (requieren sesión y `MG_VAPID_*`): suscribir el navegador con sus preferencias, recordar un paso de satélite 5 min antes y enviar una de prueba |
| `GET /api/alertas` · `POST /api/alertas` · `PATCH\|DELETE /api/alertas/{id}` · `GET /api/alertas/{id}/comprobar` · `PUT /api/alertas/prefs` | Alertas de radio y salidas de la persona (tropo; HF: mejora, tormenta con Kp ≥ N o **apertura de una banda** en el QTH; satélites; tiempo en el QTH o en una ruta guardada: viento, racha, lluvia, oleaje, **helada, calor, nieve** o aviso oficial), con tope diario y horario de silencio; máximo 24; ver `alertas.py` |
| `GET /api/conversaciones?q=&limite=` · `GET\|PUT\|PATCH\|DELETE /api/conversaciones/{uuid}` · `DELETE /api/conversaciones` | Conversaciones con el asistente guardadas en la cuenta (las sube el dispositivo si la persona lo activa): solo texto, sin fotos; máximo 200 de 120 mensajes; caducan a los 12 meses. `PUT` no pisa una copia más reciente del servidor (`actualizada`). MCP: `list_conversations`, `get_conversation`, `update_conversation`, `delete_conversation`; asistente: herramienta `conversaciones` |
| `POST /api/rutas/gpx` `{gpx, nombre?, modo}` | Guarda una ruta desde un GPX (track o route) con su **traza real** (≤ 600 puntos) y 10 puntos de paso; sin `nombre`, el del GPX; con un nombre existente la sustituye. `POST /api/route` y `POST /api/salidas` aceptan `ruta_id` y usan esa traza (sin Valhalla). MCP: `import_gpx`, `plan_route(route_id)`; asistente: `ruta`/`planificar_salida` con `ruta_guardada` |
| `POST /api/partes` `{ruta_id \| waypoints \| gpx, modo, salida, titulo, grupo, plan_b, notas, zona}` · `GET /api/parte/{token}[?formato=json]` · `GET /api/partes` · `DELETE /api/parte/{token}` | **Parte de salida** para el grupo: salida, llegada, hora límite para darse la vuelta, ocaso y margen de luz, tramos críticos, equipo, avisos oficiales, plan B y tabla a la hora de paso. Devuelve un enlace **público** (token aleatorio, sin sesión, caduca a los 7 días; máx. 30 al día por persona). MCP: `create_trip_briefing`, `list_trip_briefings`; asistente: `parte_salida` |
| `GET\|POST /api/diario` · `GET\|PATCH\|DELETE /api/diario/{id}` · `POST /api/diario/{id}/repaso` · `GET /api/diario/limites` | **Diario de salidas**: guarda lo previsto en cada punto a su hora de paso (si la salida es en ≤ 72 h, o las `muestras` que mandes), y el repaso lo compara con lo medido por estaciones oficiales y APRS a ≤ 20 km y ±45 min, con un veredicto. `limites` resume con qué rachas, frío y lluvia previstos disfrutaste (4-5) o te diste la vuelta. Máx. 300 salidas. MCP: `log_outing`, `list_outings`, `update_outing`, `review_outing`, `delete_outing`, `my_outdoor_limits`; asistente: `diario_salidas` |
| `POST /api/observaciones` `{tipo, lat, lon, intensidad?, texto?, foto?}` · `GET /api/observaciones?lat=&lon=&km=&horas=` · `GET /api/observaciones/mias` · `GET /api/observaciones/{id}/foto` · `DELETE /api/observaciones/{id}` | **Observaciones de personas** («aquí graniza»): 13 tipos, intensidad 1-3, texto ≤ 140 y foto JPEG opcional (≤ 2 MB, se le quitan EXIF/XMP). Se ven 6 h con la posición redondeada a ~1 km y sin autor; se borran a los 7 días; máx. 20 al día. MCP: `report_observation`, `get_user_reports`; asistente: `reportar` (propone y se confirma con un botón) y `observaciones` (las incluye) |
| `GET /api/activacion/cerca?lat=&lon=&km=&programa=sota\|pota\|todos&q=` · `GET /api/activacion?ref=\|lat=&lon=` | **Modo activación SOTA/POTA**: cumbres SOTA (lista oficial, renovada cada 7 días) y parques POTA (pota.app) cerca o por nombre; informe con veredicto, mejor tramo de 3 h en 48 h (HF, tropo, satélites y tiempo para la antena), temperatura en la cumbre, repetidores, frecuencias de llamada, reglas y material. MCP: `find_activation_spots`, `plan_activation`; asistente: `activacion` |
| `GET /api/prevision/momento?lat=&lon=&hora=` · `POST /api/prevision/momento` `{momentos: [{lat, lon, hora, id?}]}` (≤ 20, ≤ 8 lugares) | **El tiempo en un momento** (citas del calendario, hasta 5 días): cielo, temperatura, lluvia y % de modelos que la dan, viento, rachas, confianza, consejos (paraguas, abrigo…) y avisos oficiales vigentes a esa hora. Solo lugar y hora: la app nunca manda títulos ni asistentes, y no se guarda nada. MCP: `forecast_at`, `forecast_at_many`; asistente: `tiempo_evento` |
| `GET/POST /api/actividades` · `PATCH/DELETE /api/actividades/{id}` · `GET /api/actividades/{id}/ventanas?lat=&lon=` · `GET /api/actividades/mejor` · `POST /api/actividades/probar` · `GET /api/actividades/plantillas` | **Mis actividades** (cuenta; ≤ 12): tus límites (temperatura, viento, rachas, lluvia por tramo, % de modelos con lluvia, nubes, humedad, tormenta), franja horaria, días y duración mínima; franjas de 5 días en que se cumplen todos, la próxima de cada una y, si no hay, lo que falla. `avisar` (con lugar) crea una alerta de tipo `actividad`: una vez por franja que empiece en 36 h. `probar` no necesita cuenta. MCP: `my_activities`, `save_activity`, `delete_activity`, `best_windows`, `try_activity_limits`; asistente: `mejor_momento` |
| `GET /api/mar/parte?lat=&lon=&actividad=&orientacion_mar=` · `GET /api/mar/actividades` | **Parte de mar y playa** (48 h) para baño, kayak, paddle, vela, surf o pesca: por hora, nivel (0 bien, 1 precaución, 2 desaconsejado) y motivos (olas, viento, rachas, **terral** con la orientación de la costa estimada, tormenta, agua fría), bandera orientativa de baño, agua, mareas (pleamar/bajamar del nivel del mar del modelo) y mejores franjas de día. Alerta de tipo `mar` (franja buena en 24 h). `/api/mar` añade `nivel_m`. MCP: `sea_report`, `sea_activities`; asistente: `parte_mar` y `crear_alerta` tipo mar |
| `GET /api/clima/anomalia?lat=&lon=` · `GET /api/clima/dia?lat=&lon=&fecha=` | **¿Es normal este tiempo?** Frente a 1991–2020 (ERA5, celda de 0,25°): hoy y 7 días (anomalía de la máxima, categoría, récords del día y si se batirían), últimos 30 días y mes en curso (anomalía y % de la lluvia normal), días seguidos sin llover y lluvia del año. Las normales se calculan una vez por celda en segundo plano (≈ 780 consultas de Open-Meteo; como mucho 3 al día y con la cuota holgada): mientras, **202** `{pendiente, mensaje}`. MCP: `climate_anomaly`, `climate_day`; asistente: `clima` |
| `GET /api/radio/es?lat=&lon=&banda=6m\|4m\|2m` | **Esporádica E ahora** con spots reales de PSKReporter (últimos 15 min; una descarga compartida por banda cada 5 min como mucho, 15 min de espera si falla): nubes (puntos medios de los saltos de 700–2400 km, agrupados por locator de 4), estado para tu QTH (`cerrada`, `en_la_zona`, `abierta`), rumbo y alcance (~2× la distancia a la nube), recepciones a menos de 300 km, foEs y MUF estimadas para 2000 km y `posible_2m`. MCP: `sporadic_e`; asistente: `vhf`; alerta tipo `es` {lat, lon, banda} |
| `GET /api/radio/tropo?lat=&lon=` | **Tropo por direcciones**: gradiente de refractividad en el punto y a 150 km en 8 rumbos (una consulta multipunto a Open-Meteo, caché 3 h), peor de las 24 h por rumbo y el mejor. MCP: `tropo_directions` |
| `GET /api/radio/vhf?lat=&lon=` | Resumen VHF: Es en 6 m + tropo por direcciones y una frase. MCP: `vhf_now` |
| `GET /api/energia?lat=&lon=&kwp=&inclinacion=&orientacion=&consumo_kwh=&duracion_h=` | **Energía en casa**: mejores horas (36 h) para gastar `consumo_kwh` en `duracion_h` horas seguidas, con el coste según el PVPC (solo España) y el % que cubren tus placas (irradiancia en el plano de Open-Meteo; orientación en grados de brújula, 180 = sur). Producción por hora y por día y resumen del precio. MCP: `energy_best_hours`; asistente: `energia`; alerta tipo `energia` (cada noche, la mejor franja de mañana) |
| `GET /api/energia/precios` | PVPC horario de hoy y mañana (Red Eléctrica, caché compartida 30 min) y `proximas`: desde la hora en curso, cada hora con `nivel` (barata/media/cara por tercios) y `periodo` 2.0TD (punta/llano/valle), la de ahora, mínimo/máximo/media, `tramos` de horas seguidas del mismo nivel y `mejores_bloques` de 1–4 h. `/api/energia` también trae `nivel` y `periodo` por hora y `precio.tramos`. MCP: `electricity_prices`, `electricity_prices_next_hours`; asistente: `precio_luz` |
| `GET /api/energia/aparatos` | Catálogo de aparatos de casa con potencia y uso típicos (nevera, lavadora, termo, coche eléctrico, emisora de HF…) y sus alias. MCP: `appliance_catalog` |
| `POST /api/energia/consumo` `{aparatos: [{id o nombre, cantidad?, potencia_w?, horas_dia?, usos_semana?, kwh_uso?, kwh_dia?, standby_w?, desplazable?, duracion_h?}], lat?, lon?, precio_fijo?}` | **Consumo de luz por aparatos**: kWh/día y /mes y €/mes con la media del PVPC de las próximas 24 h (o `precio_fijo`; fuera de España 0,15 €/kWh orientativo), desglose y % por aparato, el que más gasta, y para lo que se puede mover de hora (lavadora, termo, coche…) su bloque más barato y lo que ahorrarías al mes. Lo del catálogo se completa solo; lo demás necesita potencia y horas (o kWh por uso y usos). Solo término de energía. MCP: `electricity_consumption`; asistente: `consumo_luz` (acumula lo que le vas diciendo) |
| `GET/PUT/DELETE /api/energia/aparatos/mios` · `GET /api/energia/consumo/mio?precio_fijo=` | Tu lista de aparatos (cuenta, máx. 60) y el cálculo con ella. Se borra con la cuenta y sale en «mis datos». MCP: `my_appliances`, `save_my_appliances`; asistente: `consumo_luz` con `accion` añadir/quitar/ver/guardar |
| `GET/PUT/DELETE /api/energia/instalacion` · `GET /api/energia/mia` | Tus placas y consumo típico guardados (cuenta; lugar a ~1 km) y el cálculo con ellos. Se borran con la cuenta y salen en «mis datos». MCP: `my_solar_setup`, `save_solar_setup` |
| `GET /api/montana?lat=&lon=&altitud=` | **Montaña y nieve**: tiempo EN LA CUMBRE (Open-Meteo con `elevation`; sin `altitud`, la del terreno) en 72 h: temperatura y sensación, isoterma de 0 °C, cota de nieve (isoterma − 300 m cuando precipita), nieve nueva y en el suelo, viento y rachas; nivel por hora (0/1/2) con motivos, resumen por día, mejores franjas de día (8–18 h, ≥ 3 h) y aludes. MCP: `mountain_report`; asistente: `montana`; alerta tipo `montana` {lat, lon, altitud?, variable nieve\|cota\|viento\|aludes, umbral} |
| `GET /api/montana/aludes?lat=&lon=` | Peligro de aludes: boletín nivológico de AEMET (Pirineo catalán y navarro-aragonés, con `AEMET_API_KEY`; caché 3 h), nivel europeo 1-5 leído del texto, y enlaces oficiales. MCP: `avalanche_bulletin` |
| `GET\|POST /api/rutas` · `GET\|DELETE /api/rutas/{id}` | Rutas guardadas de la persona (2-10 puntos, modo `foot`, `car` o `sea`; máximo 20) |
| `GET\|PUT /api/me/memoria` · `POST /api/me/memoria/notas` · `DELETE /api/me/memoria/notas[/{id}]` | Memoria de preferencias del asistente (opt-in, 20 notas × 140 car., caduca a los 12 meses; rechaza datos sensibles o identificadores) |
| `GET /api/me/datos` | Acceso y portabilidad (RGPD): todo lo que se guarda de la persona en JSON descargable, sin claves de API |
| `GET /api/oficial?lat=&lon=` | Predicción oficial a 8 días del Meteocat (solo Cataluña; requiere `METEOCAT_API_KEY`; plan de 100 consultas/mes: caché 18 h y topes propios de 90/mes y 5/día) |
| `GET /api/radio/ventanas?lat=&lon=&modo=fijo\|portatil` | Tramos de 3 h (48 h) con nota de HF, tropo, satélites y campo |
| `GET /api/locator?lat=&lon=` o `?loc=` | Maidenhead ↔ coordenadas |

## Perfil y cuaderno (cabecera `Authorization: Bearer <clave>`)
| Método y ruta | Descripción |
|---|---|
| `POST /api/profile` | Crea un perfil anónimo y devuelve la clave (solo se muestra una vez) |
| `GET/PUT/DELETE /api/profile` | Ajustes (QTH, favoritos) / borrar todo |
| `GET /api/qso` · `POST /api/qso` | Listar (filtros `q`, `band`, `mode`, `status`) / añadir contacto |
| `PATCH/DELETE /api/qso/{id}` | Marcar QSL enviada/recibida, editar, borrar |
| `GET /api/qso/stats` · `GET /api/qso/adif` · `POST /api/qso/import` | Estadísticas, exportar y importar ADIF |
| `POST /api/qsl/{lotw\|eqsl\|qrz}/subir` · `POST /api/qsl/{servicio}/confirmaciones` | Subir los contactos pendientes e importar confirmaciones (además, sesión o identidad de la cuenta con el servicio conectado; ver [QSL-SERVICIOS.md](QSL-SERVICIOS.md)) |

`GET /api/qsl/servicios` (estado) y `PUT|DELETE /api/qsl/servicios/{servicio}` (credenciales cifradas, **solo con la sesión de la web**) van con la cuenta.

## Descargas por enlace
`GET /api/descargar/{token}`: fichero que preparó el MCP (ADIF, respuestas grandes). **Público** (sin sesión), pero el token va firmado y caduca en una hora; 404 si es falso o ha caducado.
`POST /api/descargas` (solo `X-Admin-Token`, uso interno del MCP) guarda el contenido y devuelve `{enlace, nombre_archivo, tipo_mime, tamano, caduca_en_minutos}`.

## Administración (`X-Admin-Token`)
`POST /api/admin/repeaters`, `POST /api/admin/repeaters/sync`, `POST /api/admin/repeaters/{id}/coverage`.

## Cuenta, IA y asistente
| Método y ruta | Descripción |
|---|---|
| `GET /api/me/settings` · `PUT /api/me/settings` | IA sí/no, proveedor, modelo, claves guardadas (solo «••••1234») y **Mi ubicación** (`home` {lat, lon, name}; `null` la borra) |
| `PUT/DELETE /api/me/key` · `GET /api/me/models?provider=` · `POST /api/me/test` | Clave propia (cifrada), catálogo de modelos y prueba de conexión |
| `POST /api/assistant` | Chat: `{messages, lat?, lon?, name?, section?, home?}`; usa tu proveedor y modelo, el lugar abierto y tu ubicación. **Con herramientas**: el modelo puede buscar pueblos por nombre y llamar a previsión, avisos, aire, mar, comparar, actividad, ruta, observaciones, propagación, HF, repetidores, satélites, astro, portátil, ventanas y locator (hasta 4 vueltas). Devuelve `{answer, model, herramientas[], lugares[]}` |
| `POST /api/assistant/stream` | Lo mismo que `/api/assistant` pero en flujo (SSE, `text/event-stream`): eventos `{t:"herr",items}` con las herramientas que va consultando y `{t:"fin",answer,model,herramientas,lugares,tarjetas}` al terminar (o `{t:"error",status,detail}`). Las acciones que cambian datos (`guardar_lugar`, `usar_como_mi_ubicacion`, `anotar_qso`, `avisar_paso`) solo devuelven una tarjeta con botón: no se ejecutan hasta que la persona lo confirma. |
| `DELETE /api/me` | Borra tus ajustes y claves |

Desde el servicio MCP (red interna) las rutas `/api/me/*`, `/api/assistant` y `/api/forecast/ai` aceptan `X-Admin-Token` + `X-Act-As: <sub>` para actuar en nombre de la persona
autenticada con OAuth; desde fuera, solo con la sesión.
