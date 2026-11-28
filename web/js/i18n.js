// Idioma de la interfaz sin build: español (original) e inglés.
// - El idioma sale de Ajustes (localStorage «mg-lang») o, si no hay, del navegador: español para es/ca/gl/eu y el resto en inglés.
// - t("texto en español") devuelve la traducción (o el mismo texto si no la hay).
// - La interfaz fija se escribe en español en el HTML de cada sección; en inglés, un observador traduce los nodos de texto y los atributos
//   (title, aria-label, placeholder, alt) cuyo texto completo esté en el diccionario. No toca el contenido generado por la IA (.mb, .md),
//   los campos editables ni lo marcado con translate="no" o data-no-i18n.
import { EN, EN_PAT } from "./i18n-en.js";

const SUPPORTED = ["es", "en"];
const fromNavigator = () => {
  for (const l of navigator.languages || [navigator.language || "es"]) {
    const b = String(l).toLowerCase().split("-")[0];
    if (["es", "ca", "gl", "eu"].includes(b)) return "es";
    if (b) return "en";
  }
  return "es";
};
const stored = () => { try { const v = JSON.parse(localStorage.getItem("mg-lang")); return SUPPORTED.includes(v) ? v : null; } catch { return null; } };

/** Idioma elegido en Ajustes ("es" | "en") o null si sigue al navegador. */
export const langChoice = stored();
export const lang = langChoice || fromNavigator();
/** Locale para Intl y toLocale*(): en inglés, en-GB (24 h y día antes que mes, como en el resto de la app). */
export const LOC = lang === "en" ? "en-GB" : "es";

export function setLang(v) {
  try { v ? localStorage.setItem("mg-lang", JSON.stringify(v)) : localStorage.removeItem("mg-lang"); } catch {}
  location.reload();
}

/** Traduce un texto fijo de la interfaz (clave = texto en español). */
export function t(s) {
  if (lang === "es" || s == null) return s;
  const k = String(s), h = EN[k];
  if (h !== undefined) return h;
  for (const [re, f] of EN_PAT) { const m = k.match(re); if (m) return typeof f === "function" ? f(...m) : k.replace(re, f); }
  return k;
}
// Traduce conservando los espacios de los extremos (los nodos de texto del HTML los llevan).
const tr = (s) => {
  const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(s), core = m[2];
  if (!core || core.length > 400 || !/[A-Za-zÁÉÍÓÚáéíóúÑñ¿¡]/.test(core)) return s;
  const out = t(core);
  return out === core ? s : m[1] + out + m[3];
};

const SKIP = "script,style,code,pre,[translate=no],[data-no-i18n],[contenteditable=true]";   // subárboles que no se tocan (la IA va en data-no-i18n)
const TEXT_SKIP = SKIP + ",textarea";
const ATTRS = ["title", "aria-label", "placeholder", "alt", "data-tip"];
const skip = (el) => !el || el.closest?.(SKIP);

function fixAttrs(el) {
  for (const a of ATTRS) { const v = el.getAttribute(a); if (v) { const n = tr(v); if (n !== v) el.setAttribute(a, n); } }
}
/** Traduce un subárbol del DOM ya pintado. */
export function translateTree(root) {
  if (lang === "es" || !root) return;
  if (root.nodeType === 3) { if (!root.parentElement?.closest(TEXT_SKIP)) { const n = tr(root.data); if (n !== root.data) root.data = n; } return; }
  if (root.nodeType !== 1 && root.nodeType !== 9 && root.nodeType !== 11) return;
  if (root.nodeType === 1) { if (skip(root)) return; fixAttrs(root); }
  const w = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.nodeType === 1 && n.matches(SKIP) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    if (n.nodeType === 1) fixAttrs(n);
    else if (n.parentElement?.tagName !== "TEXTAREA") { const v = tr(n.data); if (v !== n.data) n.data = v; }
  }
}

/** Pone lang en <html>, traduce lo que ya hay y vigila lo que pinten las secciones. */
export function startI18n() {
  document.documentElement.lang = lang;
  if (lang === "es") return;
  translateTree(document.body);
  document.title = t(document.title);
  const meta = document.querySelector('meta[name="description"]');
  if (meta) meta.content = t(meta.content);
  new MutationObserver((list) => {
    for (const m of list) {
      if (m.type === "childList") m.addedNodes.forEach(translateTree);
      else if (m.type === "characterData") translateTree(m.target);
      else if (m.type === "attributes" && !skip(m.target)) fixAttrs(m.target);
    }
  }).observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  new MutationObserver(() => { const n = t(document.title); if (n !== document.title) document.title = n; }).observe(document.querySelector("title"), { childList: true });
}
