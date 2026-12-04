// Modos de pantalla (dic-2026): «campo» (más grande y con más contraste, para usar al aire libre o con guantes) y «noche roja»
// (todo en rojo y oscuro, mapa incluido, para no perder la visión nocturna al operar de noche o mirar estrellas). Se recuerda en el dispositivo.
import { LS } from "./util.js";

export const MODOS = [["", "Normal"], ["campo", "Campo: más grande y con más contraste"], ["rojo", "Noche roja: conserva la visión nocturna"]];
export const modo = () => { const v = LS.get("mg-modo", ""); return MODOS.some(([k]) => k === v) ? v : ""; };

export function aplicar(v = modo()) {
  const root = document.documentElement;
  if (v) root.dataset.modo = v; else delete root.dataset.modo;
  if (v === "rojo") { root.dataset.temaPrevio = root.dataset.theme || ""; root.dataset.theme = "dark"; }
  else if ("temaPrevio" in root.dataset) { root.dataset.temaPrevio ? (root.dataset.theme = root.dataset.temaPrevio) : delete root.dataset.theme; delete root.dataset.temaPrevio; }
  document.querySelector('meta[name="theme-color"][media*="dark"]')?.setAttribute("content", v === "rojo" ? "#000000" : "#0B0D10");
}

export function poner(v) { LS.set("mg-modo", v || ""); aplicar(v || ""); }
aplicar();
