import { LOC, lang } from "./i18n.js";
export { LOC, lang, t } from "./i18n.js";
export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => [...r.querySelectorAll(s)];
export const nf = new Intl.NumberFormat(LOC, { maximumFractionDigits: 0 });
export const nf1 = new Intl.NumberFormat(LOC, { maximumFractionDigits: 1 });
export const minus = (s) => String(s).replace("-", "−");
export const t0 = (v) => (v == null ? "–" : minus(nf.format(v)));
/* ---------- Unidades de pantalla (solo para mostrar: lo que se guarda, se envía a la API y los umbrales siguen en métricas) ----------
 * Preferencia «mg-unidades» en localStorage: "met" | "imp" | ausente (automático: imperiales si el idioma es inglés y el navegador es en-US). */
const UNI_OK = ["met", "imp"];
export const unidadesChoice = (() => { try { const v = JSON.parse(localStorage.getItem("mg-unidades")); return UNI_OK.includes(v) ? v : null; } catch { return null; } })();
const navUS = () => { try { return String((navigator.languages || [navigator.language])[0] || "").toLowerCase() === "en-us"; } catch { return false; } };
/** true si se muestran unidades imperiales (°F, mph, in, ft, mi). */
export const IMP = unidadesChoice ? unidadesChoice === "imp" : lang === "en" && navUS();
export function setUnidades(v) {
  try { v ? localStorage.setItem("mg-unidades", JSON.stringify(v)) : localStorage.removeItem("mg-unidades"); } catch {}
  location.reload();
}
/** Etiquetas de unidad para la preferencia actual. La temperatura con grados a secas («21°») sigue igual en ambas. */
export const U = IMP ? { temp: "°F", viento: "mph", lluvia: "in", nieve: "in", altura: "ft", dist: "mi" }
  : { temp: "°C", viento: "km/h", lluvia: "mm", nieve: "cm", altura: "m", dist: "km" };
const num = (v) => (v == null || v === "" || !Number.isFinite(+v) ? null : +v);
/** Conversión numérica (para gráficos y cálculos de pantalla). Devuelve null si no hay dato. */
export const cv = {
  temp: (c) => { c = num(c); return c == null ? null : IMP ? c * 9 / 5 + 32 : c; },
  /** Diferencia de temperatura (sin el +32). */
  dtemp: (c) => { c = num(c); return c == null ? null : IMP ? c * 9 / 5 : c; },
  viento: (k) => { k = num(k); return k == null ? null : IMP ? k / 1.609344 : k; },
  lluvia: (mm) => { mm = num(mm); return mm == null ? null : IMP ? mm / 25.4 : mm; },
  nieve: (cm) => { cm = num(cm); return cm == null ? null : IMP ? cm / 2.54 : cm; },
  altura: (m) => { m = num(m); return m == null ? null : IMP ? m / 0.3048 : m; },
  dist: (km) => { km = num(km); return km == null ? null : IMP ? km / 1.609344 : km; },
};
const nf2 = new Intl.NumberFormat(LOC, { maximumFractionDigits: 2 });
const fx = (v, d) => (v == null ? "–" : minus((d === 2 ? nf2 : d === 1 ? nf1 : nf).format(d ? v : Math.round(v))));
const join = (s, u, sp) => (u ? `${s}${sp}${u}` : s);
/** Temperatura: fmtTemp(20) → «20°» / «68°»; fmtTemp(20, true) → «20 °C» / «68 °F». dec: decimales. */
export const fmtTemp = (c, unit = false, dec = 0) => { const v = cv.temp(c); return v == null ? "–" : unit ? `${fx(v, dec)} ${U.temp}` : `${fx(v, dec)}°`; };
export const fmtDTemp = (c, unit = true, dec = 1) => { const v = cv.dtemp(c); return v == null ? "–" : unit ? `${fx(v, dec)} ${U.temp}` : `${fx(v, dec)}°`; };
/** Viento: fmtViento(36) → «36 km/h» / «22 mph»; unit=false → solo la cifra. */
export const fmtViento = (k, unit = true) => join(fx(cv.viento(k), 0), unit && cv.viento(k) != null ? U.viento : "", " ");
/** Lluvia: mm con 1 decimal, pulgadas con 2. */
export const fmtLluvia = (mm, unit = true) => join(fx(cv.lluvia(mm), IMP ? 2 : 1), unit && cv.lluvia(mm) != null ? U.lluvia : "", " ");
export const fmtNieve = (cm, unit = true) => join(fx(cv.nieve(cm), 1), unit && cv.nieve(cm) != null ? U.nieve : "", " ");
/** Alturas y desniveles (m / ft) y oleaje (dec=1). */
export const fmtAltura = (m, unit = true, dec = 0) => join(fx(cv.altura(m), dec), unit && cv.altura(m) != null ? U.altura : "", " ");
/** Distancias (km / mi). */
export const fmtDist = (km, unit = true, dec = 1) => join(fx(cv.dist(km), dec), unit && cv.dist(km) != null ? U.dist : "", " ");
/** Cifras dentro de los textos de reglas del backend («Rachas de 60 km/h», «lluvia (1.2 mm)», «Cota de nieve (1500 m)…», «km 2–5: …»),
 * en español o ya traducidos, pasadas a la unidad de pantalla. Solo pantalla: el backend sigue decidiendo niveles en métricas.
 * Es conservador: «2 m/70 cm» (bandas de radio), «10 m» de las notas de método y los nudos/millas náuticas no se tocan. */
const NUM = String.raw`(−?-?\d+(?:[.,]\d+)?)`;
const pn = (n) => +String(n).replace("−", "-").replace(",", ".");
export const fmtTxt = (s) => (!IMP || s == null ? s : String(s)
  .replace(new RegExp(`${NUM} ?km/h`, "g"), (_, n) => fmtViento(pn(n)))
  .replace(new RegExp(`${NUM} ?mm/h`, "g"), (_, n) => `${fmtLluvia(pn(n))}/h`)
  .replace(new RegExp(`${NUM} ?cm/h`, "g"), (_, n) => `${fmtNieve(pn(n))}/h`)
  .replace(new RegExp(`${NUM} ?mm\\b`, "g"), (_, n) => fmtLluvia(pn(n)))
  .replace(new RegExp(`${NUM} ?°C`, "g"), (_, n) => fmtTemp(pn(n), true))
  .replace(new RegExp(`\\(${NUM} m\\)`, "g"), (_, n) => `(${fmtAltura(pn(n))})`)
  .replace(new RegExp(`(Oleaje de|Waves of) ${NUM} m\\b`, "g"), (_, a, n) => `${a} ${fmtAltura(pn(n), true, 1)}`)
  .replace(new RegExp(`^km ${NUM} ?[–-] ?${NUM}:`), (_, a, b) => `${U.dist} ${fmtDist(pn(a), false)}–${fmtDist(pn(b), false)}:`));
export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
export const LS = {
  get(k, d = null) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} },
};
/** Mensaje comprensible para un fallo de la API sin detalle propio. */
export const httpMsg = (st) => st === 429 ? "Demasiadas consultas seguidas: espera un minuto y vuelve a intentarlo."
  : st === 401 || st === 403 ? "No tienes permiso para esto. Vuelve a iniciar sesión."
  : st === 404 ? "No se ha encontrado lo que buscabas."
  : st >= 500 ? "El servidor no responde ahora mismo. Inténtalo de nuevo en unos minutos."
  : `Error ${st}`;
/** Añade Accept-Language con el idioma de la interfaz (no el del navegador): el backend redacta en inglés los textos de reglas si es «en». */
export const withLang = (opts = {}) => {
  const h = new Headers(opts.headers || {});
  if (!h.has("accept-language")) h.set("accept-language", lang === "en" ? "en" : "es");
  return { ...opts, headers: h };
};
export const api = async (url, opts) => {
  let r;
  try { r = await fetch(url, withLang(opts)); }
  catch { throw new Error(navigator.onLine === false ? "Sin conexión. Cuando vuelva la red, inténtalo de nuevo." : "No se ha podido contactar con el servidor. Comprueba tu conexión."); }
  const off = document.getElementById("offline");
  if (off) off.hidden = !r.headers.get("x-from-cache");
  if (r.status === 401 && r.headers.get("x-auth") === "login") { location.href = "/api/auth/login?return_to=" + encodeURIComponent(location.pathname + location.search); return new Promise(() => {}); }
  if (!r.ok) { const e = await r.json().catch(() => ({})); throw new Error(typeof e.detail === "string" ? e.detail : httpMsg(r.status)); }
  return r.json();
};
export const debounce = (fn, ms = 250) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
export const COMPASS = LOC === "es" ? ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]
  : ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
export const compass = (d) => COMPASS[Math.round(d / 22.5) % 16];
export const wd = (iso) => { const [y, m, d] = iso.slice(0, 10).split("-").map(Number); return new Date(y, m - 1, d).toLocaleDateString(LOC, { weekday: "short", day: "numeric" }).replace(".", ""); };
export const hh = (iso) => iso.slice(11, 13) + "h";
export const fmtMin = (m) => (m >= 60 ? `${Math.floor(m / 60)} h ${String(Math.round(m % 60)).padStart(2, "0")} min` : `${Math.round(m)} min`);
export const fmtDT = (iso) => new Date(iso).toLocaleString(LOC, { weekday: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
export const slug = (lat, lon) => `${lat.toFixed(3)},${lon.toFixed(3)}`;

/* ----- Maidenhead ----- */
export function toLocator(lat, lon) {
  lon += 180; lat += 90;
  let s = String.fromCharCode(65 + Math.floor(lon / 20), 65 + Math.floor(lat / 10));
  lon %= 20; lat %= 10;
  s += Math.floor(lon / 2) + "" + Math.floor(lat);
  lon = (lon % 2) * 12; lat = (lat % 1) * 24;
  return s + String.fromCharCode(97 + Math.floor(lon), 97 + Math.floor(lat));
}
export function fromLocator(loc) {
  const u = loc.trim().toUpperCase();
  if (!/^[A-R]{2}\d{2}([A-X]{2})?$/.test(u)) return null;
  let lon = (u.charCodeAt(0) - 65) * 20 - 180 + +u[2] * 2, lat = (u.charCodeAt(1) - 65) * 10 - 90 + +u[3], w = 2, h = 1;
  if (u.length >= 6) { lon += (u.charCodeAt(4) - 65) / 12; lat += (u.charCodeAt(5) - 65) / 24; w = 1 / 12; h = 1 / 24; }
  return { lat: lat + h / 2, lon: lon + w / 2 };
}
export const distKm = (a, b) => {
  const p = Math.PI / 180, dl = (b.lon - a.lon) * p, dp = (b.lat - a.lat) * p;
  const x = Math.sin(dp / 2) ** 2 + Math.cos(a.lat * p) * Math.cos(b.lat * p) * Math.sin(dl / 2) ** 2;
  return 12742 * Math.asin(Math.sqrt(x));
};
export const bearing = (a, b) => {
  const p = Math.PI / 180, dl = (b.lon - a.lon) * p;
  const y = Math.sin(dl) * Math.cos(b.lat * p), x = Math.cos(a.lat * p) * Math.sin(b.lat * p) - Math.sin(a.lat * p) * Math.cos(b.lat * p) * Math.cos(dl);
  return (Math.atan2(y, x) / p + 360) % 360;
};
