CREATE EXTENSION IF NOT EXISTS postgis;

-- Observaciones de balizas APRS (solo con posición)
CREATE TABLE IF NOT EXISTS obs (
  id           BIGSERIAL PRIMARY KEY,
  callsign     TEXT        NOT NULL,
  ts           TIMESTAMPTZ NOT NULL DEFAULT now(),
  geom         GEOGRAPHY(Point, 4326) NOT NULL,
  wind_dir     REAL, wind_ms REAL, gust_ms REAL, temp_c REAL,
  rain_1h_mm   REAL, rain_24h_mm REAL, humidity REAL, pressure_hpa REAL
);
ALTER TABLE obs ALTER COLUMN ts SET DEFAULT clock_timestamp();
CREATE INDEX IF NOT EXISTS obs_geom_gix ON obs USING GIST (geom);
CREATE INDEX IF NOT EXISTS obs_call_ts  ON obs (callsign, ts DESC);
CREATE INDEX IF NOT EXISTS obs_ts       ON obs (ts DESC);

-- Repetidores de radioaficionado
CREATE TABLE IF NOT EXISTS repeaters (
  id          BIGSERIAL PRIMARY KEY,
  name        TEXT NOT NULL,
  callsign    TEXT,
  band        TEXT,                -- 2m, 70cm, 10m, ...
  freq_mhz    DOUBLE PRECISION NOT NULL,   -- salida del repetidor (RX del usuario)
  shift_khz   INTEGER,             -- desplazamiento (p. ej. -600)
  tone_hz     REAL,                -- subtono CTCSS de acceso
  mode        TEXT DEFAULT 'FM',   -- FM, DMR, D-STAR, C4FM...
  height_m    REAL DEFAULT 10,     -- altura de antena sobre el suelo
  range_km    REAL DEFAULT 40,
  source      TEXT,
  geom        GEOGRAPHY(Point, 4326) NOT NULL,
  coverage    GEOGRAPHY(Polygon, 4326),
  coverage_at TIMESTAMPTZ,
  UNIQUE (callsign, freq_mhz)
);
CREATE INDEX IF NOT EXISTS rep_geom_gix ON repeaters USING GIST (geom);
CREATE INDEX IF NOT EXISTS rep_cov_gix  ON repeaters USING GIST (coverage);

-- Extensión de repetidores (BrandMeister / HearHam / manual)
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS network     TEXT;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS color_code  SMALLINT;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS dmr_id      INTEGER;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS power_w     REAL;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS city        TEXT;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS website     TEXT;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS last_seen   TIMESTAMPTZ;
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS updated_at  TIMESTAMPTZ DEFAULT now();
CREATE INDEX IF NOT EXISTS rep_call ON repeaters (callsign);
ALTER TABLE repeaters ADD COLUMN IF NOT EXISTS precision_km REAL;   -- posición aproximada (p. ej. por localizador): ± km

-- Propuestas de la comunidad: repetidores nuevos, correcciones o bajas; se publican al aprobarlas (paquete R3)
CREATE TABLE IF NOT EXISTS repetidor_propuestas (
  id          BIGSERIAL PRIMARY KEY,
  sub         TEXT NOT NULL,
  accion      TEXT NOT NULL CHECK (accion IN ('nuevo', 'corregir', 'baja')),
  repetidor   BIGINT,
  datos       JSONB NOT NULL DEFAULT '{}',
  comentario  TEXT,
  estado      TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'aprobada', 'rechazada')),
  nota        TEXT,
  creado      TIMESTAMPTZ NOT NULL DEFAULT now(),
  revisado    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS rep_prop_sub ON repetidor_propuestas (sub);
CREATE INDEX IF NOT EXISTS rep_prop_estado ON repetidor_propuestas (estado);

-- Nombres de emisoras FM propuestos por la comunidad (las FM locales oficiales no dicen qué radio son); paquete N-radio
CREATE TABLE IF NOT EXISTS radio_nombres (
  id          BIGSERIAL PRIMARY KEY,
  sub         TEXT NOT NULL,
  sitio       TEXT NOT NULL,
  mhz         DOUBLE PRECISION NOT NULL,
  nombre      TEXT NOT NULL,
  comentario  TEXT,
  estado      TEXT NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'aprobada', 'rechazada')),
  nota        TEXT,
  creado      TIMESTAMPTZ NOT NULL DEFAULT now(),
  revisado    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS radio_nombres_sub ON radio_nombres (sub);
CREATE INDEX IF NOT EXISTS radio_nombres_estado ON radio_nombres (estado);

-- Datos de radio al día: última foto de cada fuente (Arcom: filas de emisores; MTDFP: fecha y tamaño de cada listado) y parches
-- de la Arcom que se aplican sobre data/radiodifusion.json al arrancar (paquete N-radio)
CREATE TABLE IF NOT EXISTS radiodifusion_fuentes (
  fuente      TEXT PRIMARY KEY,
  firma       JSONB NOT NULL,
  comprobado  TIMESTAMPTZ NOT NULL DEFAULT now(),
  cambiado    TIMESTAMPTZ,
  resumen     JSONB
);
CREATE TABLE IF NOT EXISTS radiodifusion_parches (
  id          BIGSERIAL PRIMARY KEY,
  ruta        TEXT NOT NULL,
  accion      TEXT NOT NULL CHECK (accion IN ('alta', 'baja')),
  emisor      JSONB NOT NULL,
  detectado   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Perfiles anónimos (clave secreta) para sincronizar favoritos y cuaderno entre dispositivos, API y MCP
CREATE TABLE IF NOT EXISTS profiles (
  key_hash   TEXT PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  settings   JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS qsos (
  id        BIGSERIAL PRIMARY KEY,
  key_hash  TEXT NOT NULL REFERENCES profiles(key_hash) ON DELETE CASCADE,
  call      TEXT NOT NULL,
  qso_at    TIMESTAMPTZ NOT NULL,
  band      TEXT, mode TEXT, freq_mhz DOUBLE PRECISION,
  rst_sent  TEXT, rst_rcvd TEXT, grid TEXT, name TEXT, notes TEXT,
  qsl_sent  BOOLEAN NOT NULL DEFAULT FALSE,
  qsl_rcvd  BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS qsos_key_at ON qsos (key_hash, qso_at DESC);
CREATE TABLE IF NOT EXISTS kv_cache (
  k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- OAuth del MCP (registro dinámico de clientes y tokens con caducidad; ver oauth.py)
CREATE TABLE IF NOT EXISTS oauth_clients (
  client_id     TEXT PRIMARY KEY,
  secret_hash   TEXT,
  name          TEXT NOT NULL,
  redirect_uris JSONB NOT NULL,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
  id                 BIGSERIAL PRIMARY KEY,
  sub                TEXT NOT NULL,
  email              TEXT,
  client_id          TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
  access_hash        TEXT NOT NULL UNIQUE,
  expires_at         TIMESTAMPTZ NOT NULL,
  refresh_hash       TEXT UNIQUE,
  refresh_expires_at TIMESTAMPTZ,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  revoked_at         TIMESTAMPTZ
);

-- Sesiones de la web (inicio de sesión con la cuenta de Guilda Work; ver auth.py)
CREATE TABLE IF NOT EXISTS web_sessions (
  token_hash TEXT PRIMARY KEY,
  sub        TEXT NOT NULL,
  email      TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS web_sessions_exp ON web_sessions (expires_at);

-- Ajustes de la cuenta (IA interna, proveedor, modelo y claves propias CIFRADAS; ver account.py)
CREATE TABLE IF NOT EXISTS user_settings (
  sub        TEXT PRIMARY KEY,
  settings   JSONB NOT NULL DEFAULT '{}'::jsonb,
  keys       JSONB NOT NULL DEFAULT '{}'::jsonb,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Verificación de los modelos: temperatura prevista por cada modelo a 12 y 24 h vista en los lugares principales y lo que midieron después las
-- estaciones oficiales cercanas (XEMA/METAR). Sirve para ver qué modelo acierta más en cada zona (ver verif.py).
CREATE TABLE IF NOT EXISTS verif_pred (
  lugar TEXT NOT NULL, modelo TEXT NOT NULL, lead_h SMALLINT NOT NULL, valida TIMESTAMPTZ NOT NULL,
  emitida TIMESTAMPTZ NOT NULL DEFAULT now(), pred_c REAL NOT NULL,
  obs_c REAL, n_est SMALLINT, verificada TIMESTAMPTZ,
  PRIMARY KEY (lugar, modelo, lead_h, valida)
);
CREATE INDEX IF NOT EXISTS verif_pred_valida ON verif_pred (valida DESC);
-- Viento (m/s) y lluvia (mm en la hora) previstos y medidos, y lo medido por las balizas APRS cercanas (nov-2026; columnas sin valor
-- por defecto: añadirlas no reescribe la tabla)
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS pred_viento REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS pred_lluvia REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_viento REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_lluvia REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_aprs_c REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_aprs_viento REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_aprs_lluvia REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS n_aprs SMALLINT;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS verificada_aprs TIMESTAMPTZ;
-- Verificación representativa (dic-2026): altitud del lugar (DEM de Open-Meteo), altitud mediana de las estaciones usadas, lo medido sin
-- reducir y el método (2 = solo estaciones de altitud parecida y temperatura reducida a la altitud del lugar con 6,5 °C/km; 0 = descartada
-- al no poder recalcularse). Las filas con método NULL son del método antiguo y se vuelven a verificar solas al arrancar (verif.reverificar).
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS alt_lugar REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS alt_obs REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS obs_c_crudo REAL;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS metodo_obs SMALLINT;
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS alt_aprs REAL;
-- Probabilidad de lluvia (≥ 0,2 mm en la hora, %) del modelo «conjunto» (ensemble.py): con obs_lluvia da la puntuación de Brier
ALTER TABLE verif_pred ADD COLUMN IF NOT EXISTS prob_lluvia REAL;

-- Altitud del terreno (DEM) de puntos sueltos, redondeados a ~100 m: balizas APRS y lugares (ver altitudes.py). No caduca: el relieve no cambia.
CREATE TABLE IF NOT EXISTS altitud_punto (
  lat3 REAL NOT NULL, lon3 REAL NOT NULL, alt REAL NOT NULL, PRIMARY KEY (lat3, lon3)
);

-- Notificaciones push (Web Push): un dispositivo suscrito por fila. El «endpoint» identifica el navegador ante su servicio de push y se trata como dato
-- personal: se borra al desactivar, al borrar la cuenta o tras 90 días sin entregas (ver push.py). La ubicación se redondea a ~1 km.
CREATE TABLE IF NOT EXISTS push_subs (
  endpoint TEXT PRIMARY KEY, sub TEXT NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
  lat REAL, lon REAL, nombre TEXT, avisos BOOLEAN NOT NULL DEFAULT TRUE, nivel_min SMALLINT NOT NULL DEFAULT 2, pasos BOOLEAN NOT NULL DEFAULT TRUE,
  creada TIMESTAMPTZ NOT NULL DEFAULT now(), ultimo_ok TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS push_subs_sub ON push_subs (sub);
CREATE TABLE IF NOT EXISTS push_cola (
  id BIGSERIAL PRIMARY KEY, endpoint TEXT NOT NULL REFERENCES push_subs(endpoint) ON DELETE CASCADE, cuando TIMESTAMPTZ NOT NULL,
  titulo TEXT NOT NULL, cuerpo TEXT NOT NULL, url TEXT NOT NULL DEFAULT '/', clave TEXT, enviada TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS push_reglas (
  id BIGSERIAL PRIMARY KEY, endpoint TEXT NOT NULL REFERENCES push_subs(endpoint) ON DELETE CASCADE,
  variable TEXT NOT NULL, umbral REAL NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, nombre TEXT, creada TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (endpoint, variable, lat, lon)
);
CREATE UNIQUE INDEX IF NOT EXISTS push_cola_clave ON push_cola (endpoint, clave) WHERE clave IS NOT NULL;
CREATE INDEX IF NOT EXISTS push_cola_pend ON push_cola (cuando) WHERE enviada IS NULL;

-- Rutas guardadas de cada persona (cuenta de Guilda Work): las usan las alertas en ruta y el planificador de salidas (ver rutas_guardadas.py)
CREATE TABLE IF NOT EXISTS rutas_guardadas (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, nombre TEXT NOT NULL, modo TEXT NOT NULL DEFAULT 'foot', waypoints JSONB NOT NULL,
  creada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS rutas_guardadas_sub ON rutas_guardadas (sub);
-- las importadas de un GPX guardan su traza ([[lat, lon], …] ≤ 600 puntos) y su longitud
ALTER TABLE rutas_guardadas ADD COLUMN IF NOT EXISTS traza JSONB;
ALTER TABLE rutas_guardadas ADD COLUMN IF NOT EXISTS distancia_km REAL;

-- Alertas de radioaficionado y salidas (ver alertas.py): de la PERSONA (llegan a todos sus dispositivos con notificaciones), con tope diario y silencio
CREATE TABLE IF NOT EXISTS alertas_prefs (
  sub TEXT PRIMARY KEY, max_dia SMALLINT NOT NULL DEFAULT 6, silencio_desde SMALLINT, silencio_hasta SMALLINT,
  zona TEXT NOT NULL DEFAULT 'Europe/Madrid', actualizada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS alertas (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, tipo TEXT NOT NULL, nombre TEXT, params JSONB NOT NULL,
  activa BOOLEAN NOT NULL DEFAULT TRUE, creada TIMESTAMPTZ NOT NULL DEFAULT now(), ultima TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS alertas_sub ON alertas (sub);
CREATE TABLE IF NOT EXISTS alertas_envios (
  sub TEXT NOT NULL, clave TEXT NOT NULL, cuando TIMESTAMPTZ NOT NULL DEFAULT now(), titulo TEXT,
  PRIMARY KEY (sub, clave)
);
CREATE INDEX IF NOT EXISTS alertas_envios_cuando ON alertas_envios (sub, cuando DESC);

-- Conversaciones con el asistente guardadas en la cuenta (ver conversaciones.py): solo texto, sin fotos; caducan a los 12 meses sin tocarse
CREATE TABLE IF NOT EXISTS conversaciones (
  sub TEXT NOT NULL, id UUID NOT NULL, titulo TEXT, fijada BOOLEAN NOT NULL DEFAULT FALSE, mensajes JSONB NOT NULL,
  creada TIMESTAMPTZ NOT NULL DEFAULT now(), actualizada TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (sub, id)
);
CREATE INDEX IF NOT EXISTS conversaciones_recientes ON conversaciones (sub, actualizada DESC);

-- Partes de salida compartidos por enlace (ver partes.py): token aleatorio, caducan a los 7 días
CREATE TABLE IF NOT EXISTS partes (
  token TEXT PRIMARY KEY, sub TEXT, datos JSONB NOT NULL, creado TIMESTAMPTZ NOT NULL DEFAULT now(), caduca TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS partes_sub ON partes (sub, creado DESC);

-- Diario de salidas (ver diario.py): lo previsto en cada punto a su hora de paso, lo medido después (repaso), valoración y si te diste la vuelta
CREATE TABLE IF NOT EXISTS diario (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, nombre TEXT NOT NULL, inicio TIMESTAMPTZ NOT NULL, fin TIMESTAMPTZ, ruta_id BIGINT,
  puntos JSONB NOT NULL DEFAULT '[]'::jsonb, repaso JSONB, valoracion SMALLINT, vuelta BOOLEAN NOT NULL DEFAULT false, notas TEXT,
  creada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS diario_sub ON diario (sub, inicio DESC);

-- Cuaderno conectado (ver qsl_servicios.py): qué se ha subido y confirmado en LoTW, eQSL y QRZ, y las credenciales CIFRADAS de cada persona
ALTER TABLE qsos ADD COLUMN IF NOT EXISTS servicios JSONB NOT NULL DEFAULT '{}'::jsonb;
CREATE TABLE IF NOT EXISTS qsl_credenciales (
  sub TEXT NOT NULL, servicio TEXT NOT NULL, cifrado TEXT NOT NULL, publico JSONB NOT NULL DEFAULT '{}'::jsonb,
  estado JSONB NOT NULL DEFAULT '{}'::jsonb, actualizado TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (sub, servicio)
);

-- Descargas por enlace firmado del MCP (ADIF y respuestas grandes): caducan en 1 h y se borran a las 2 h (ver descargas.py)
CREATE TABLE IF NOT EXISTS descargas (
  id BIGSERIAL PRIMARY KEY, sub TEXT, nombre TEXT NOT NULL, tipo TEXT NOT NULL, contenido BYTEA NOT NULL, creada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS descargas_creada ON descargas (creada);

-- Verificación en lugares extra que pide cada persona (favoritos o Mi ubicación; máx. 5 por persona y 40 en total; ver verif.py)
CREATE TABLE IF NOT EXISTS verif_extra (
  clave TEXT PRIMARY KEY, lat DOUBLE PRECISION NOT NULL, lon DOUBLE PRECISION NOT NULL, nombre TEXT NOT NULL, creado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS verif_extra_sub (
  sub TEXT NOT NULL, clave TEXT NOT NULL REFERENCES verif_extra(clave) ON DELETE CASCADE, creado TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (sub, clave)
);
CREATE INDEX IF NOT EXISTS verif_pred_lugar ON verif_pred (lugar, lead_h, valida);

-- APRS en vivo: ÚLTIMA posición de cada estación oída por el ingestor (sin recorridos; se borra a las 24 h; ver aprs_vivo.py)
CREATE TABLE IF NOT EXISTS aprs_estaciones (
  callsign TEXT PRIMARY KEY, ts TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), geom GEOGRAPHY(Point, 4326) NOT NULL,
  simbolo TEXT, velocidad_kmh REAL, rumbo SMALLINT, altitud_m REAL, comentario TEXT
);
CREATE INDEX IF NOT EXISTS aprs_estaciones_geom ON aprs_estaciones USING GIST (geom);
CREATE INDEX IF NOT EXISTS aprs_estaciones_ts ON aprs_estaciones (ts DESC);

-- Reputación de las balizas APRS (reputacion.py): congelada, al sol o desviada frente a sus vecinas; las que no están «ok» no se usan
CREATE TABLE IF NOT EXISTS aprs_reputacion (
  callsign TEXT PRIMARY KEY, estado TEXT NOT NULL, sesgo_c REAL, sesgo_dia_c REAL, sesgo_noche_c REAL, horas INTEGER NOT NULL DEFAULT 0,
  actualizada TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Observaciones de las personas (ver reportes.py): se ven 6 h, se borran a los 7 días; foto JPEG sin metadatos
CREATE TABLE IF NOT EXISTS reportes (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, tipo TEXT NOT NULL, intensidad SMALLINT, texto TEXT, lat REAL NOT NULL, lon REAL NOT NULL,
  geom GEOGRAPHY(Point, 4326) NOT NULL, foto BYTEA, creado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS reportes_geom ON reportes USING GIST (geom);
CREATE INDEX IF NOT EXISTS reportes_creado ON reportes (creado DESC);
CREATE INDEX IF NOT EXISTS reportes_sub ON reportes (sub, creado DESC);

-- Cumbres SOTA (lista oficial, renovada cada 7 días) y parques POTA vistos (ver activacion.py)
CREATE TABLE IF NOT EXISTS cumbres (
  ref TEXT PRIMARY KEY, programa TEXT NOT NULL, nombre TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, alt_m INT, puntos INT,
  geom GEOGRAPHY(Point, 4326) NOT NULL, actualizado TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cumbres_geom ON cumbres USING GIST (geom);

-- Mis actividades: límites propios para buscar franjas buenas (ver mis_actividades.py). Lugar redondeado a ~1 km; se borran con la cuenta
CREATE TABLE IF NOT EXISTS actividades (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, nombre TEXT NOT NULL, icono TEXT, base TEXT, limites JSONB NOT NULL,
  desde SMALLINT NOT NULL DEFAULT 8, hasta SMALLINT NOT NULL DEFAULT 20, dias SMALLINT[] NOT NULL DEFAULT '{0,1,2,3,4,5,6}',
  duracion_h SMALLINT NOT NULL DEFAULT 2, lugar JSONB, creada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS actividades_sub ON actividades (sub);

-- Energía en casa: placas y consumo típico de la persona (ver energia.py). Lugar redondeado a ~1 km; se borra con la cuenta
CREATE TABLE IF NOT EXISTS energia_instalaciones (
  sub TEXT PRIMARY KEY, datos JSONB NOT NULL, actualizada TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Consumo de luz: los aparatos que la persona tiene enchufados (ver consumo_luz.py). Se borra con la cuenta
CREATE TABLE IF NOT EXISTS energia_aparatos (
  sub TEXT PRIMARY KEY, lista JSONB NOT NULL, actualizada TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Normales 1991-2020 (ERA5) por celda de 0,25°: se calculan una vez y se comparten (ver clima.py). No son datos de nadie
CREATE TABLE IF NOT EXISTS clima_normales (
  lat REAL NOT NULL, lon REAL NOT NULL, datos JSONB NOT NULL, creada TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (lat, lon)
);

-- Radio FM / DAB+: cobertura estimada de cada centro emisor (radiodifusion.py; id del sitio de data/radiodifusion.json)
CREATE TABLE IF NOT EXISTS radiodifusion_cobertura (
  sitio         TEXT PRIMARY KEY,
  anillo        JSONB NOT NULL,          -- [[lat, lon], …]
  radio_km      REAL,
  calculada_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE radiodifusion_cobertura ADD COLUMN IF NOT EXISTS firma TEXT;   -- parámetros del centro con que se calculó

-- Favoritos de radio de cada persona: repetidores (ref = id) y centros emisores FM/DAB+ (ref = id del sitio). Ver radio_practica.py
CREATE TABLE IF NOT EXISTS radio_favoritos (
  id      BIGSERIAL PRIMARY KEY,
  sub     TEXT NOT NULL,
  tipo    TEXT NOT NULL CHECK (tipo IN ('repetidor', 'emisora', 'radio')),
  ref     TEXT NOT NULL,
  nombre  TEXT,
  creado  TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (sub, tipo, ref)
);
-- «radio» (dic-2026): una radio por su nombre (ref = nombre), no un centro emisor
ALTER TABLE radio_favoritos DROP CONSTRAINT IF EXISTS radio_favoritos_tipo_check;
ALTER TABLE radio_favoritos ADD CONSTRAINT radio_favoritos_tipo_check CHECK (tipo IN ('repetidor', 'emisora', 'radio'));

-- Rendimiento (dic-2026): agregados por hora y ruta del servidor y métricas que manda la app (sin persona)
CREATE TABLE IF NOT EXISTS rendimiento_rutas (
  hora    TIMESTAMPTZ NOT NULL,
  ruta    TEXT NOT NULL,
  n       INTEGER NOT NULL,
  p50_ms  DOUBLE PRECISION NOT NULL,
  p95_ms  DOUBLE PRECISION NOT NULL,
  max_ms  DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (hora, ruta)
);
CREATE TABLE IF NOT EXISTS rendimiento_app (
  id            BIGSERIAL PRIMARY KEY,
  recibido      TIMESTAMPTZ NOT NULL DEFAULT now(),
  version       TEXT NOT NULL,
  build         TEXT NOT NULL,
  modelo        TEXT,
  ios           TEXT,
  arranque_ms   DOUBLE PRECISION,
  hoy_datos_ms  DOUBLE PRECISION,
  hoy_cache     BOOLEAN,
  bloqueos_s    DOUBLE PRECISION,
  memoria_mb    DOUBLE PRECISION,
  peticiones    INTEGER,
  bytes_red     BIGINT,
  origen        TEXT NOT NULL DEFAULT 'app'
);
CREATE INDEX IF NOT EXISTS rendimiento_app_recibido ON rendimiento_app (recibido);

-- Recorridos grabados (modo «Strava» de la app, ver recorridos.py): traza GPS [[lat, lon, ele, segundos]], estadísticas y lo que midieron las estaciones
CREATE TABLE IF NOT EXISTS recorridos (
  id BIGSERIAL PRIMARY KEY, sub TEXT NOT NULL, nombre TEXT NOT NULL, deporte TEXT NOT NULL DEFAULT 'pie',
  inicio TIMESTAMPTZ, fin TIMESTAMPTZ, traza JSONB NOT NULL DEFAULT '[]'::jsonb, stats JSONB NOT NULL DEFAULT '{}'::jsonb,
  tiempo JSONB, notas TEXT, ruta_id BIGINT, creada TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS recorridos_sub ON recorridos (sub, inicio DESC);
