# Privacidad y RGPD · Meteo Guilda / Radio Guilda

Resumen de qué datos personales trata la aplicación, para qué, durante cuánto tiempo y cómo se ejercen los derechos. El responsable es **Guilda Work**.
Todo lo que sigue es **opcional y desactivado por defecto**, salvo la sesión (necesaria para usar la web).

| Dato | Para qué | Base legal | Dónde | Conservación | Cómo se borra |
|---|---|---|---|---|---|
| Sesión (identificador de cuenta y correo de Guilda Work) | Acceder y separar los ajustes de cada persona | Ejecución del servicio | `web_sessions`, `user_settings` | Mientras dure la sesión / la cuenta | Cerrar sesión; «Borrar mis ajustes y claves» |
| Ajustes: IA, modelo, «Mi ubicación» (redondeada a ~100 m) | Respuestas sobre «aquí» y elección de proveedor | Ejecución del servicio | `user_settings` | Hasta que la persona los borre | Ajustes → Cuenta |
| Claves de API propias (cifradas con Fernet) | Usar el proveedor de IA elegido | Consentimiento (las introduce ella) | `user_settings.keys` | Hasta que las quite | «Quitar clave»; «Borrar mis ajustes y claves» |
| **Memoria del asistente** (notas de preferencias) | Adaptar las respuestas | **Consentimiento** (opt-in) | `user_settings.settings.memoria` | **12 meses** por nota | Borrar nota / todo; desactivar la memoria; borrar la cuenta |
| **Notificaciones push** (endpoint del navegador, claves de cifrado, ubicación a ~1 km, preferencias) | Avisos oficiales y recordatorios de pasos | **Consentimiento** (permiso del navegador + activarlo en Ajustes) | `push_subs`, `push_cola` | Hasta desactivarlas; **90 días** sin entregas correctas | Desactivar en Ajustes → Avisos; borrar la cuenta |
| **Alertas de radio y salidas** (tipo, parámetros con el lugar a ~1 km, tope diario, silencio y zona horaria, títulos de lo enviado) | Avisar de lo que la persona pide | **Consentimiento** (las crea ella; llegan por las notificaciones) | `alertas`, `alertas_prefs`, `alertas_envios` | Hasta que las borre; lo enviado, **30 días** | Borrar en Ajustes → Avisos; borrar la cuenta |
| Rutas guardadas (nombre y puntos de paso) | Alertas en ruta y planificador de salidas | Ejecución del servicio | `rutas_guardadas` | Hasta que la persona las borre (máx. 20) | Rutas → «Mis rutas guardadas»; borrar la cuenta |
| Conversaciones con el asistente (solo texto, sin fotos) | Verlas en todos los dispositivos, el MCP y que el asistente retome lo hablado | Consentimiento: la persona activa «Guardar en tu cuenta» en la app | `conversaciones` | 12 meses sin tocarse (máx. 200) | Historial de conversaciones; `DELETE /api/conversaciones`; borrar la cuenta |
| Partes de salida (ruta, horas, grupo y notas que escribe quien lo crea) | Compartir el plan con el grupo por un enlace | Acción de la persona (botón «Compartir parte»); el enlace es público para quien lo tenga | `partes` | 7 días (se borran al caducar) | Anularlo (`DELETE /api/parte/{token}`); borrar la cuenta |
| Diario de salidas (fechas, recorrido aproximado ≤ 12 puntos, previsión y medidas, valoración y notas) | Comparar previsión y realidad y calcular tus límites | Acción de la persona (apuntar la salida) | `diario` | Hasta que la borres (máx. 300) | Borrar cada salida; descarga de datos; borrar la cuenta |
| Mis actividades (nombre, límites, franja, días y lugar opcional a ~1 km) | Buscar las franjas en que se cumplen tus límites y avisarte si lo pides | Acción de la persona (crearlas) | `actividades` (y su alerta en `alertas`) | Hasta que las borres (máx. 12) | Borrar cada actividad; descarga de datos; borrar la cuenta |
| Observaciones enviadas (tipo, intensidad, texto, posición a ~100 m y foto sin metadatos) | Que otras personas sepan qué está pasando cerca | Acción de la persona (botón «Enviar») | `reportes` | Se muestran 6 h (posición a ~1 km, sin autor); se borran a los 7 días | Borrar cada una; descarga de datos; borrar la cuenta |
| Lugar y hora de tus citas (solo si activas «El tiempo en tus citas» en la app; nunca título, notas ni asistentes) | Decirte qué tiempo hará en cada cita | Consentimiento: permiso de Calendario de iOS y ajuste en la app | — (no se guarda: se calcula y se responde) | Nada | Desactivarlo en la app o quitar el permiso en Ajustes de iOS |
| **Credenciales de LoTW, eQSL y QRZ** (cifradas con Fernet; solo se muestra el usuario o los 4 últimos caracteres) | Subir contactos e importar confirmaciones | Consentimiento (las introduce ella, solo en la web) | `qsl_credenciales` | Hasta que las quite | «Quitar» en Radio → Cuaderno → Servicios; borrar la cuenta |
| Lugares que pide verificar (hasta 5, redondeados a ~1 km, con su nombre) | Informe «Quién acierta más» en sus lugares | Ejecución del servicio (los elige ella) | `verif_extra_sub` (el lugar y sus datos de verificación son comunes) | Hasta que los quite | Quitar en el informe; borrar la cuenta |
| **Fotos enviadas al asistente** (dic-2026) | Que la IA describa el cielo, las nubes o un aparato | **Consentimiento** (la adjunta ella) | No se guardan: viajan con la pregunta al proveedor de IA elegido y en el historial del chat del dispositivo solo queda «foto» | 0 | — |
| Cuaderno QSL y favoritos | Funciones de radio y lugares | Ejecución del servicio | Perfil de sincronización (`profiles`, `qsos`) | Hasta que la persona los borre | Ajustes → Sincronización y API |

## Memoria del asistente (2.5)
- **Opt-in**: viene apagada. Al activarla se guarda la fecha del consentimiento; retirarlo (apagarla) **borra todo lo recordado**.
- **El asistente nunca guarda nada solo**: propone una nota con un botón «Recordar» y solo se guarda cuando la persona lo pulsa (o la escribe ella en Ajustes → Memoria).
- **Minimización**: máximo 20 notas de 140 caracteres, por categorías (actividades, lugares, radio, unidades, estilo, otras).
- **Datos que se rechazan** (el servidor lo comprueba, no solo el modelo): categorías especiales del art. 9 (salud, creencias, ideología, origen, orientación sexual…) e identificadores (correos, teléfonos, enlaces, DNI, IBAN, claves). Es un filtro de mejor esfuerzo.
- **Destinatarios**: las notas activas se incluyen en el contexto de cada consulta al proveedor de IA elegido por la persona (por defecto Mistral, UE; o su propio proveedor). Se presentan al modelo como *datos*, no como instrucciones.
- **Derechos**: ver (lista en Ajustes), rectificar/suprimir (borrar nota a nota o todo), portabilidad (`GET /api/me/datos`, JSON) y retirar el consentimiento.

## Notificaciones push (4.3)
- **Web Push con VAPID**. La clave VAPID solo identifica el sitio (`https://radio.guildawork.com`), nunca a una persona. El contenido va cifrado de extremo a extremo hasta el navegador.
- **El servicio de push** (Google FCM, Mozilla, Apple…) conoce el identificador del navegador y que se envía algo; no ve el contenido. Solo se aceptan endpoints de esos servicios (evita SSRF).
- **Mínimo dato**: ubicación redondeada a ~1 km (la de «Mi ubicación» al guardar), nivel de aviso y qué quiere recibir. Máximo 5 dispositivos por cuenta.
- **Sin entregas durante 90 días** → se borra el dispositivo; si el navegador da error 404/410 (baja), se borra al instante.

## APRS en vivo (datos de terceros)
Las posiciones APRS son públicas por diseño (las estaciones las emiten a la red APRS-IS y se ven en servicios como aprs.fi). Aun así se guarda lo mínimo:
la **última** posición de cada indicativo oído en la zona del ingestor (sin recorridos), su símbolo, velocidad, rumbo, altitud y un comentario de 60
caracteres como mucho, y se **borra a las 24 h** (`aprs_estaciones`). Los datos meteo de las balizas siguen su propia retención (7 días, `obs`).

## Ejercicio de derechos
- **Acceso y portabilidad**: Ajustes → Memoria → «Descargar todos mis datos» (`/api/me/datos`). No incluye las claves de API.
- **Supresión**: Ajustes → Cuenta → «Borrar mis ajustes y claves» (`DELETE /api/me`) elimina ajustes, claves, memoria y conversaciones del asistente, dispositivos de notificaciones, alertas, rutas guardadas, partes de salida, diario de salidas, actividades, observaciones enviadas y credenciales de LoTW, eQSL y QRZ.
- **Retirada del consentimiento**: desactivar la memoria / las notificaciones.
- Cualquier otra solicitud: a la persona responsable de Guilda Work.

## Radar, conjuntos y AEMET (dic-2026)

El radar de RainViewer se sirve a través del propio servidor (`/api/radar`): el navegador no se conecta a RainViewer y no le llega la IP de quien mira el mapa. Los conjuntos de Open-Meteo y las observaciones de AEMET se piden desde el servidor con las coordenadas del lugar (las de los lugares principales o las que la persona abre), igual que el resto de la previsión. Las fotos al asistente no se guardan en el servidor.
