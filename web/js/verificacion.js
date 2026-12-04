// «Quién acierta más»: informe mensual de verificación de modelos y lugares extra de la persona (hasta 5). Ver backend/meteoguilda/verif.py.
import { $, $$, api, esc, nf1, LS, t } from "./util.js";
import { getQth } from "./qth.js";

const json = { "content-type": "application/json" };
const mesActual = () => new Date().toISOString().slice(0, 7);
const signo = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + nf1.format(Math.abs(v));

// «Modelos» que no lo son: la previsión de Guilda (corregida y ponderada), la media simple (referencia) y la mediana de los conjuntos
const PSEUDO = { guilda: "Guilda", media: "Referencia", conjunto: "Conjuntos" };
const tagPs = (id) => (PSEUDO[id] ? ` <span class="vm-tag vm-ps-${id}">${esc(t(PSEUDO[id]))}</span>` : "");

function tabla(l) {
  if (!l.a_24h.length) return `<p class="note">${esc(l.nota || "Sin datos este mes.")}</p>`;
  return `<div class="tablewrap"><table><thead><tr><th>Modelo</th><th>Error a 24 h</th><th>Sesgo</th><th>±2 °C</th><th>Mes anterior</th><th>N</th></tr></thead><tbody>
    ${l.a_24h.filter((m, i) => i < 6 || PSEUDO[m.modelo]).map((m, i) => `<tr${PSEUDO[m.modelo] ? ` class="vm-ps"` : ""}><td>${i === 0 ? "<b>" : ""}${esc(m.etiqueta)}${i === 0 ? "</b>" : ""}${tagPs(m.modelo)}</td><td class="num">±${nf1.format(m.mae_c)}°</td><td class="num">${signo(m.sesgo_c)}°</td><td class="num">${m.acierto_2c_pct} %</td><td class="num">${m.mae_mes_anterior_c != null ? `±${nf1.format(m.mae_mes_anterior_c)}°` : "–"}</td><td class="num">${m.n}</td></tr>`).join("")}
    </tbody></table></div>`;
}

// ---------- Acierto de la previsión (concurso): error medio y sesgo por modelo, variable y fuente (GET /api/verificacion/metricas) ----------
const VENT = [["24h", "24 h"], ["7d", "7 días"], ["30d", "30 días"]];
const VARS = [["temperatura", "Temperatura", 1], ["viento", "Viento", 1], ["lluvia", "Lluvia", 2]];   // [clave, nombre, decimales]
const fmt = (v, d) => new Intl.NumberFormat(nf1.resolvedOptions().locale, { minimumFractionDigits: d, maximumFractionDigits: d }).format(v);
const sg = (v, d) => (v > 0 ? "+" : v < 0 ? "−" : "±") + fmt(Math.abs(v), d);

/** Une las listas de oficial y APRS por modelo; orden: primero los que tienen dato oficial (de menor a mayor error) y luego los de solo APRS. */
function filas(par) {
  const m = new Map();
  for (const fu of ["oficial", "aprs"]) for (const x of par?.[fu] || []) { const r = m.get(x.modelo) || { modelo: x.modelo, etiqueta: x.etiqueta }; r[fu] = x; m.set(x.modelo, r); }
  const k = (r) => [r.oficial ? 0 : 1, r.oficial?.mae ?? r.aprs?.mae ?? 99];
  return [...m.values()].sort((a, b) => { const [a1, a2] = k(a), [b1, b2] = k(b); return a1 - b1 || a2 - b2; });
}

function celda(x, d, unidad, maxMae, lluvia) {
  if (!x) return `<td class="vm-c"><span class="vm-nd" aria-label="${esc(t("Sin datos"))}">–</span></td>`;
  const w = Math.max(4, Math.round(100 * x.mae / (maxMae || 1)));
  return `<td class="vm-c"><span class="vm-v">${fmt(x.mae, d)} <small>${esc(unidad)}</small></span>
    <span class="vm-bar" aria-hidden="true"><i style="width:${w}%"></i></span>
    <small class="vm-s"><span>sesgo</span> ${sg(x.sesgo, d)}${lluvia && x.acierto_lluvia_pct != null ? ` · <span>acierta</span> ${x.acierto_lluvia_pct} %` : ""} · <abbr title="${esc(t("comparaciones"))}">n</abbr> ${x.n}</small></td>`;
}

function bloqueVar(m, ven, [k, nombre, d]) {
  const par = m.ventanas?.[ven]?.[k], u = m.unidades?.[k] || "", rs = filas(par);
  const mejor = m.mejor?.[ven]?.[k] || {};
  const top = mejor.oficial || mejor.aprs;
  const maxMae = Math.max(0, ...rs.flatMap((r) => [r.oficial?.mae, r.aprs?.mae].filter((v) => v != null)));
  const head = `<h3 class="vm-h"><span>${esc(nombre)}</span>${top ? ` <span class="vm-best"><span>Mejor</span> <b>${esc(top)}</b></span>` : ""}</h3>`;
  if (!rs.length) return `<section class="vm-var">${head}<p class="note vm-empty">${k === "temperatura" ? "Aún no hay comparaciones suficientes en este periodo." : "Se empezó a registrar hace poco: aún no hay comparaciones suficientes."}</p></section>`;
  const cuerpo = rs.map((r) => {
    const gana = r.etiqueta === top;
    const cls = [gana && "vm-win", PSEUDO[r.modelo] && "vm-ps"].filter(Boolean).join(" ");
    return `<tr${cls ? ` class="${cls}"` : ""}><th scope="row">${esc(r.etiqueta)}${gana ? ' <span class="vm-tag">Mejor</span>' : ""}${tagPs(r.modelo)}</th>${celda(r.oficial, d, u, maxMae, k === "lluvia")}${celda(r.aprs, d, u, maxMae, k === "lluvia")}</tr>`;
  }).join("");
  return `<section class="vm-var">${head}<div class="tablewrap"><table class="vm-t"><caption class="sr-only">${esc(nombre)}</caption>
    <thead><tr><th scope="col">Modelo</th><th scope="col">Estaciones oficiales</th><th scope="col">Balizas APRS</th></tr></thead><tbody>${cuerpo}</tbody></table></div>
    ${!(par?.aprs || []).length ? '<p class="note vm-empty">Balizas APRS: aún sin comparaciones suficientes.</p>' : ""}</section>`;
}

/** Probabilidad de lluvia de los conjuntos: puntuación de Brier, mejora frente a la climatología y diagrama de fiabilidad. */
function bloqueProb(b) {
  if (!b) return `<section class="vm-var"><h3 class="vm-h"><span>${esc(t("Probabilidad de lluvia"))}</span></h3><p class="note vm-empty">${esc(t("Los conjuntos se empezaron a verificar hace poco: aún no hay comparaciones suficientes."))}</p></section>`;
  const S = 168, pad = 26, w = S - pad - 8, X = (v) => pad + (v / 100) * w, Y = (v) => 8 + w - (v / 100) * w, nmax = Math.max(...b.fiabilidad.map((x) => x.n));
  const svg = `<svg class="vm-rel" viewBox="0 0 ${S} ${S}" role="img" aria-label="${esc(t("Diagrama de fiabilidad"))}">
    ${[0, 50, 100].map((v) => `<line class="gl" x1="${X(0)}" x2="${X(100)}" y1="${Y(v)}" y2="${Y(v)}"/><text x="${pad - 4}" y="${Y(v) + 3}" text-anchor="end">${v}</text><text x="${X(v)}" y="${S - 4}" text-anchor="middle">${v}</text>`).join("")}
    <line class="diag" x1="${X(0)}" y1="${Y(0)}" x2="${X(100)}" y2="${Y(100)}"/>
    <polyline class="rl" points="${b.fiabilidad.map((x) => `${X(x.prevista_pct)},${Y(x.observada_pct)}`).join(" ")}"/>
    ${b.fiabilidad.map((x) => `<circle class="rp" cx="${X(x.prevista_pct)}" cy="${Y(x.observada_pct)}" r="${(3 + 6 * Math.sqrt(x.n / nmax)).toFixed(1)}"><title>${x.prevista_pct}% → ${x.observada_pct}% (n ${x.n})</title></circle>`).join("")}</svg>`;
  const bss = b.bss;
  return `<section class="vm-var"><h3 class="vm-h"><span>${esc(t("Probabilidad de lluvia"))}</span> <span class="vm-best"><span>${esc(t("Conjuntos"))}</span> <b>BSS ${bss != null ? sg(bss, 2) : "–"}</b></span></h3>
    <div class="vm-prob">${svg}<div><p class="note"><span>${esc(t("Puntuación de Brier"))}</span> <b class="num">${fmt(b.brier, 3)}</b> · <span>${esc(t("climatología"))}</span> ${fmt(b.brier_climatologia, 3)} · <span>${esc(t("llovió en el"))}</span> ${fmt(b.frecuencia_lluvia_pct, 1)} % · n ${b.n}</p>
      <p class="note">${esc(t(bss == null ? "" : bss > 0.1 ? "Aporta información: acierta más que decir siempre la probabilidad media." : bss > 0 ? "Aporta algo de información frente a la probabilidad media." : "Aún no mejora a decir siempre la probabilidad media."))}</p>
      <p class="note">${esc(t("Diagrama: cuando dice X %, ¿llueve X de cada 100 veces? Cuanto más cerca de la diagonal, mejor calibrado. El tamaño del punto indica cuántos casos hay."))}</p></div></div></section>`;
}

function pintarAcierto(host, m) {
  const ven = host.dataset.periodo || "7d";
  const top = m.mejor?.[ven] || {};
  const res = VARS.map(([k, nombre]) => [nombre, top[k]?.oficial || top[k]?.aprs]).filter(([, v]) => v);
  $(".vm-body", host).innerHTML = `
    ${res.length ? `<ul class="vm-res" aria-label="${esc(t("Mejor modelo por variable"))}">${res.map(([n, v]) => `<li><span>${esc(n)}</span> <b>${esc(v)}</b></li>`).join("")}</ul>` : ""}
    ${VARS.map((v) => bloqueVar(m, ven, v)).join("")}${bloqueProb(m.probabilistica)}`;
  $$("[data-ven]", host).forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.ven === ven)));
}

async function cargarAcierto(host) {
  const body = $(".vm-body", host), lugar = host.dataset.lugar || "";
  body.setAttribute("aria-busy", "true");
  try {
    host._m = await api(`/api/verificacion/metricas?lead=24${lugar ? `&lugar=${encodeURIComponent(lugar)}` : ""}`);
    pintarAcierto(host, host._m);
  } catch (e) { body.innerHTML = `<p class="note bad">${esc(e.message)}</p>`; }
  body.removeAttribute("aria-busy");
}

/** Bloque «Acierto de la previsión»: selector de lugar y de periodo, mejor modelo por variable y tablas oficial/APRS. */
function acierto(box, lugares, actual) {
  const pre = actual?.lat != null ? lugares.find((l) => l.principal && Math.abs(l.lat - actual.lat) < 0.006 && Math.abs(l.lon - actual.lon) < 0.006) : null;
  const host = document.createElement("section");
  host.className = "vm";
  host.setAttribute("aria-labelledby", "vm-tit");
  host.dataset.periodo = "7d";
  host.dataset.lugar = pre?.lugar || "";
  host.innerHTML = `<h3 id="vm-tit" class="vm-tit">Acierto de la previsión</h3>
    <p class="note">Error medio de cada modelo a 24 h vista frente a lo medido. Cuanto más bajo, mejor.</p>
    <div class="vm-ctl">
      <div class="field"><label for="vm-lugar">Lugar</label><select id="vm-lugar"><option value="">Todos los lugares principales</option>
        ${lugares.map((l) => `<option value="${esc(l.lugar)}"${l.lugar === host.dataset.lugar ? " selected" : ""}>${esc(l.nombre)}</option>`).join("")}</select></div>
      <span class="seg" role="group" aria-label="${esc(t("Periodo"))}">${VENT.map(([k, l]) => `<button type="button" data-ven="${k}" aria-pressed="${k === host.dataset.periodo}">${l}</button>`).join("")}</span>
    </div>
    <div class="vm-body" aria-live="polite"><div class="skeleton" style="height:120px;border-radius:12px"></div></div>
    <details class="field"><summary class="note">Cómo se mide</summary><div class="note vm-met">
      <p>Cada 6 h se guarda la previsión de cada modelo y, cuando llega la hora prevista, se compara con la mediana de lo medido a 25 km o menos (40 km si no hay ninguna): estaciones oficiales (AEMET, XEMA del Meteocat y METAR; la lluvia, AEMET y XEMA) y balizas meteorológicas APRS de radioaficionados con buena reputación. Solo cuentan las estaciones a menos de 350 m de altitud del lugar, y su temperatura se lleva a la altitud del lugar (6,5 °C por km).</p>
      <p>«Guilda» es la previsión que enseña la web: cada modelo corregido de su sesgo local y ponderado por su acierto. «Referencia» es la media simple de los modelos y «Conjuntos», la mediana de los 122 escenarios de ECMWF, ICON y GEFS. Si Guilda acierta más que la referencia, la corrección funciona.</p>
      <p>Error medio: diferencia media sin signo entre lo previsto y lo medido. Sesgo: previsto menos medido; positivo = el modelo prevé de más.</p>
      <p>Viento medio a 10 m en m/s. Lluvia en mm en la hora; «acierta» = acierta si llueve o no (umbral 0,2 mm). Hacen falta al menos 3 comparaciones por modelo y periodo.</p>
      <p>Las balizas APRS suelen estar más bajas o resguardadas, así que su sesgo de viento es esperable. Las que fallan de forma persistente (sensor parado, al sol o desviado de sus vecinas) se excluyen solas.</p>
    </div></details>`;
  box.prepend(host);
  $$("[data-ven]", host).forEach((b) => b.addEventListener("click", () => { host.dataset.periodo = b.dataset.ven; if (host._m) pintarAcierto(host, host._m); }));
  $("#vm-lugar", host).addEventListener("change", (e) => { host.dataset.lugar = e.target.value; cargarAcierto(host); });
  cargarAcierto(host);
}

async function pintar(box, actual) {
  const mes = box.dataset.mes || mesActual();
  let inf, mios;
  try { [inf, mios] = await Promise.all([api(`/api/verificacion/informe?mes=${mes}`), api("/api/verificacion/mis-lugares")]); } catch (e) { box.innerHTML = `<p class="note bad">${esc(e.message)}</p>`; return; }
  const ya = (la, lo) => mios.lugares.some((x) => Math.abs(x.lat - la) < 0.006 && Math.abs(x.lon - lo) < 0.006);
  const cand = [actual, getQth()?.lat != null ? { lat: getQth().lat, lon: getQth().lon, nombre: getQth().name || "Mi ubicación" } : null, ...LS.get("mg-favs", []).map((f) => ({ lat: f.lat, lon: f.lon, nombre: f.name }))]
    .filter((x) => x && x.lat != null && !ya(x.lat, x.lon)).filter((x, i, a) => a.findIndex((y) => Math.abs(y.lat - x.lat) < 0.006 && Math.abs(y.lon - x.lon) < 0.006) === i).slice(0, 8);
  box.innerHTML = `
    <div class="row" style="gap:8px;align-items:flex-end;flex-wrap:wrap"><div class="field" style="margin:0"><label for="vf-mes">Mes</label><input id="vf-mes" type="month" value="${esc(mes)}" max="${mesActual()}"></div>
      <p class="note" style="flex:1;min-width:200px">${inf.ganador_general ? `Este mes acierta más, en conjunto: <b>${esc(inf.ganador_general)}</b>.` : "Aún no hay datos suficientes este mes."}</p></div>
    ${inf.lugares.map((l) => `<details class="field" ${l.ganador ? "open" : ""}><summary><b>${esc(l.nombre)}</b>${l.principal ? "" : " <small>(tuyo)</small>"} · ${l.ganador ? `gana ${esc(l.ganador)}` : "sin datos suficientes"} <small>· ${l.dias_con_datos} días</small></summary>${tabla(l)}</details>`).join("")}
    <div class="field"><span class="lbl">Mis lugares verificados (${mios.lugares.length}/${mios.maximo})</span>
      ${mios.lugares.map((x) => `<div class="row" style="align-items:center;gap:8px"><span style="flex:1">${esc(x.nombre)} <small class="note">· ${x.comparaciones} comparaciones</small></span><button class="btn ghost sm" type="button" data-vq="${esc(x.clave)}">Quitar</button></div>`).join("") || '<p class="note">Ninguno: solo se verifican los lugares principales.</p>'}
      ${mios.lugares.length < mios.maximo && cand.length ? `<div class="row" style="gap:6px;flex-wrap:wrap">${cand.map((c, i) => `<button class="btn ghost sm" type="button" data-va="${i}">+ ${esc(c.nombre || "Este lugar")}</button>`).join("")}</div>` : ""}
      <p class="note">${esc(mios.nota)}</p></div>
    <details class="field"><summary class="note">Cómo se calcula</summary><p class="note">${esc(inf.metodo)}</p></details>
    <p class="note" id="vf-res" role="status"></p>`;
  acierto(box, inf.lugares, actual);
  const guardar = async (lista) => { try { await api("/api/verificacion/mis-lugares", { method: "PUT", headers: json, body: JSON.stringify({ lugares: lista }) }); pintar(box, actual); } catch (e) { $("#vf-res").textContent = e.message; } };
  $("#vf-mes", box).addEventListener("change", (e) => { if (/^\d{4}-\d{2}$/.test(e.target.value)) { box.dataset.mes = e.target.value; pintar(box, actual); } });
  $$("[data-vq]", box).forEach((b) => b.addEventListener("click", () => guardar(mios.lugares.filter((x) => x.clave !== b.dataset.vq).map(({ lat, lon, nombre }) => ({ lat, lon, nombre })))));
  $$("[data-va]", box).forEach((b) => b.addEventListener("click", () => guardar([...mios.lugares.map(({ lat, lon, nombre }) => ({ lat, lon, nombre })), cand[+b.dataset.va]])));
}

/** Abre el informe en el diálogo común. `actual` = {lat, lon, nombre} del lugar que se está mirando (para ofrecer añadirlo). */
export function open(actual) {
  const dlg = $("#dlg");
  dlg.innerHTML = `<div class="dlg-in acct"><h2>Quién acierta más</h2><p class="who">Los modelos frente a estaciones oficiales y balizas APRS</p><div id="vf-body"><div class="skeleton" style="height:160px;border-radius:16px"></div></div>
    <div class="foot"><span></span><button class="btn ghost sm" type="button" id="vf-close">Cerrar</button></div></div>`;
  dlg.showModal?.();
  $("#vf-close", dlg).addEventListener("click", () => dlg.close());
  pintar($("#vf-body", dlg), actual);
}
