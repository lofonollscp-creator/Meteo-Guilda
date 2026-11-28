# Decisiones técnicas

## Lenguaje del backend: Python (FastAPI)
El trabajo es de E/S (APIs, sockets) y de datos meteorológicos (GRIB, xarray, cfgrib), donde Python tiene el
ecosistema. Con 6 lugares la carga es mínima. Rust se reserva para un componente concreto si algún día hace falta
(p. ej. el ingestor APRS con miles de paquetes/s, o procesado de rejillas).

## Base de datos: PostgreSQL + extensión PostGIS
PostGIS no es una alternativa a PostgreSQL: es una extensión del mismo servidor. La pregunta real es
"¿PostgreSQL a secas o con PostGIS?". Decisión: **PostgreSQL con PostGIS** (imagen `postgis/postgis`),
**ya migrado** (v0.2): observaciones APRS con índice GiST, repetidores con polígonos de cobertura y consultas de balizas/repetidores junto a una ruta.

| | SQLite (hoy) | PostgreSQL | PostgreSQL + PostGIS |
|---|---|---|---|
| Despliegue | Fichero, cero mantenimiento | Servicio aparte | Igual que PostgreSQL (otra imagen) |
| Series temporales | Válido a pequeña escala | Bueno (índices por tiempo, particionado) | Igual, y opcional TimescaleDB |
| Estaciones cercanas | Haversine en Python | Haversine o `earthdistance` | `ST_DWithin` con índice GiST (rápido y exacto) |
| Rutas (GPX, carretera) | Manual | Manual | `ST_LineInterpolatePoint`, `ST_Buffer`, intersecciones, muestreo cada N km |
| Escritura concurrente | Limitada (un escritor) | Excelente | Excelente |
| Coste | 0 | +~150 MB RAM | +~150 MB RAM |

Razón: el valor diferencial del proyecto es cruzar la previsión con rutas y zonas (monte, carretera, mar);
eso son consultas espaciales y PostGIS las resuelve en SQL con índices. El coste frente a PostgreSQL a secas es
prácticamente nulo.

## Favoritos y cuaderno QSL: en el navegador
De momento no hay cuentas: los lugares guardados/anclados y el cuaderno QSL se guardan en `localStorage` de cada dispositivo
(con exportación JSON y ADIF). Cuentas con sincronización quedan para una fase posterior.

## MCP como cliente fino de la API
El servidor MCP llama a la API REST (mismas cachés y límites) en vez de reimplementar la lógica; se expone por HTTP con
token Bearer y por stdio para uso local.

## Riesgo de rutas: reglas, no IA
El nivel de riesgo (verde/ámbar/rojo) y las mejores ventanas se calculan con reglas explícitas y auditables
(`routing.py`); la IA solo redacta el briefing y no puede cambiar los niveles.
El planificador de salidas por tramos (`salidas.py`, nov-2026) sigue la misma regla: añade reglas por perfil — monte (cota de nieve frente a la
altitud del tramo, sensación térmica, niebla en cotas altas, tormentas por la tarde), carretera (hielo, niebla, viento lateral, noche con lluvia) y mar
(oleaje, viento y rachas en nudos, tormenta, noche) — y el equipo sugerido también sale de reglas comprobables, no de un modelo de lenguaje.

## Idiomas de la interfaz (nov-2026)

Para el concurso internacional la web se ve en español o en inglés sin paso de compilación. `web/js/i18n.js` elige el idioma
(Ajustes › Cuenta o, si no, el navegador: es/ca/gl/eu → español; el resto → inglés), pone `lang` en `<html>` y traduce con el
diccionario `web/js/i18n-en.js`, cuya clave es el texto en español. Las secciones siguen pintando su HTML en español; en inglés, un
`MutationObserver` cambia los nodos de texto y los atributos `title`, `aria-label`, `placeholder` y `alt` cuyo texto completo esté en el
diccionario (o en una expresión de `EN_PAT` para los textos con cifras). No se traduce lo marcado con `data-no-i18n`: la respuesta de la IA,
los mensajes de la persona y el cuerpo de las guías de Aprende (que van con `lang="es"`). Fechas y números usan `Intl` con `en-GB`. El
asistente recibe `idioma: "en"` y el backend le añade una línea al prompt para que responda en inglés. Un texto nuevo sin entrada en el
diccionario se ve en español: basta con añadirlo.

Los textos que el backend redacta con reglas (motivos y niveles de riesgo de rutas y salidas, equipo sugerido, notas del contraste con
estaciones, métodos de la verificación) se traducen en el servidor con `backend/meteoguilda/textos_en.py`: la lógica sigue en español y
calcula igual, y al final, si la petición llega con `Accept-Language: en` (el front la envía siempre con el idioma de la interfaz, no el del
navegador) o `?idioma=en`, se devuelve una copia con esos textos en inglés. Los niveles y colores no dependen del idioma. Sin cabecera
(MCP, curl) sale en español. Un motivo nuevo sin entrada se queda en español; `tests/test_textos_en.py` lo detecta.

Con el mismo criterio, los mensajes de error que ve la persona (`detail` de los 4xx/5xx, el 401 de la puerta de acceso y los errores del
chat en flujo) se traducen en un manejador de excepciones con `backend/meteoguilda/errores_en.py` (tabla exacta + patrones para los que
llevan cifras o un motivo técnico detrás); `tests/test_errores_en.py` falla si un `HTTPException` con texto fijo no tiene versión inglesa.
La lectura de IA de `/api/forecast/ai` se pide en el idioma de la interfaz y su caché lleva el idioma en la clave (lugar, configuración de IA,
idioma): nunca se sirve la española a quien pide inglés ni al revés. Las guías de Aprende tienen versión inglesa en `web/js/learn-data-en.js`
(mismos ids y grupos que `learn-data.js`); si faltara una, se muestra la española con `lang="es"` y un aviso.
