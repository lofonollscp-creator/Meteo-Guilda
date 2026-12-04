// Previsión probabilista y de corto plazo (dic-2026): «Próximas 3 horas» (lluvia cada 15 min), «Escenarios» (conjuntos ECMWF·ICON·GEFS:
// abanico P10–P90, probabilidad de lluvia y de rachas), probabilidad de lluvia por día y la transparencia del postproceso (qué corrige Guilda).
import { esc, nf, nf1, wd, hh, LOC, U, cv, fmtTemp, fmtDTemp, fmtViento, fmtLluvia, t } from "./util.js";
import { renderCharts } from "./charts.js";
import { icon } from "./icons.js";

const pct = (v) => (v == null ? "–" : `${Math.round(v)}%`);
/** Color de una probabilidad de lluvia: de casi transparente (poco probable) al azul de lluvia. */
const pColor = (p) => `color-mix(in srgb, var(--rain) ${Math.round(18 + (p / 100) * 72)}%, transparent)`;

/* ---------- Próximas 3 horas ---------- */
export function paintAhora(box, d) {
  if (!box) return;
  const pasos = d?.proximas_3h || [];
  if (!pasos.length) { box.closest("section")?.setAttribute("hidden", ""); return; }
  const max = Math.max(0.5, ...pasos.map((p) => p.mm || 0)), seco = pasos.every((p) => (p.mm || 0) < 0.1) && !d.llueve_segun_estaciones;
  const est = (d.estaciones || []).filter((e) => e.lluvia_1h_mm != null);
  const midiendo = est.find((e) => e.lluvia_1h_mm >= 0.2);
  box.innerHTML = `<div class="now3">
    <div class="now3-head"><span class="now3-ic${seco ? " dry" : ""}" aria-hidden="true">${icon(seco ? "sun" : "drop", 20)}</span>
      <div><p class="now3-f">${esc(d.frase || "")}</p>
      <p class="now3-s">${midiendo ? `<span>${esc(midiendo.nombre)}</span> (${esc(midiendo.fuente || "")}, ${nf.format(midiendo.dist_km)} km) <span>mide</span> <b class="num">${esc(fmtLluvia(midiendo.lluvia_1h_mm))}</b> <span>en la última hora.</span>`
        : est.length ? `<span>Estaciones cercanas sin lluvia en la última hora.</span>` : `<span>Lluvia cada 15 minutos de los modelos de alta resolución.</span>`}</p></div></div>
    <div class="now3-bars${seco ? " dry" : ""}" role="img" aria-label="${esc(t("Lluvia prevista cada 15 minutos en las próximas 3 horas"))}">${pasos.map((p, i) => {
      const v = p.mm || 0, h = v < 0.05 ? 3 : Math.max(8, (v / max) * 100);
      return `<div class="c" title="${esc(p.hora)} · ${esc(fmtLluvia(v))}"><i class="${v < 0.05 ? "z" : ""}" style="height:${h}%"></i>${i % 4 === 0 ? `<b>${esc(p.hora)}</b>` : ""}</div>`;
    }).join("")}</div>
    <p class="now3-st">${esc(t(d.metodo || ""))}</p></div>`;
}

/* ---------- Probabilidad de lluvia por día (en «Próximos días») ---------- */
export function paintDayProbs(host, ens) {
  if (!host || !ens?.dias?.length) return;
  const por = new Map(ens.dias.map((x) => [x.fecha, x]));
  host.querySelectorAll(".day[data-f]").forEach((row) => {
    const x = por.get(row.dataset.f), slot = row.querySelector("[data-pp]");
    if (!slot) return;
    const p = x?.lluvia?.p_1;
    slot.textContent = p == null ? "" : pct(p);
    slot.className = `pp${p != null && p < 20 ? " lo" : ""}`;
    if (p != null) slot.title = `${t("Probabilidad de 1 mm o más")}: ${pct(p)}${x.lluvia.p_10 ? ` · ${t("de 10 mm o más")}: ${pct(x.lluvia.p_10)}` : ""}`;
  });
  const head = host.closest("section")?.querySelector(".label em");
  if (head && !head.dataset.pp) { head.dataset.pp = "1"; head.append(` · ${t("prob. de lluvia")}`); }
}

/* ---------- Escenarios: abanico de los conjuntos ---------- */
export function paintEscenarios(sec, ens, tramos, axisFor) {
  if (!sec) return;
  if (!ens?.disponible || !ens.pasos?.length) { sec.hidden = true; return; }
  sec.hidden = false;
  const det = new Map((tramos || []).map((x) => [x.time.slice(0, 13), x]));
  const P = ens.pasos.slice(0, 40).filter((p) => p.temp);
  const T = (i) => P[i].temp, R = (i) => P[i].racha, L = (i) => P[i].lluvia;
  const when = (i) => `${wd(P[i].time)} ${hh(P[i].time)}`;
  const guilda = (i) => { const d = det.get(P[i].time.slice(0, 13)); return d?.temp_c?.mean != null ? cv.temp(d.temp_c.mean) : null; };
  const temps = P.flatMap((p) => [p.temp.p10, p.temp.p90]).map(cv.temp);
  const defs = [
    { title: t("Temperatura: escenarios"), sub: `${U.temp} · ${t("8 de cada 10 escenarios dentro de la banda")}`, draw: "fan", lineCls: "ln t", unit: "°", H: 180,
      range: () => [Math.min(...temps), Math.max(...temps)], mean: (i) => cv.temp(T(i).p50), min: (i) => cv.temp(T(i).p10), max: (i) => cv.temp(T(i).p90), alt: guilda,
      tip: (i) => { const g = guilda(i); return `${when(i)} · ${t("mediana")} <b>${fmtTemp(T(i).p50, true)}</b> · ${t("entre")} ${fmtTemp(T(i).p10)} ${t("y")} ${fmtTemp(T(i).p90)}${g != null ? ` · Guilda ${fmtTemp(det.get(P[i].time.slice(0, 13)).temp_c.mean)}` : ""}`; } },
    { title: t("Probabilidad de lluvia"), sub: t("% de escenarios con lluvia en el tramo de 3 h"), draw: "pbars", H: 120, ticks: 2, labels: true, tickFmt: (v) => `${v}%`,
      range: () => [0, 100], mean: (i) => L(i)?.p_02 ?? 0, inner: (i) => L(i)?.p_2 ?? 0, color: pColor,
      tip: (i) => `${when(i)} · ${t("lluvia")} <b>${pct(L(i)?.p_02)}</b> · ${t("2 mm o más")} <b>${pct(L(i)?.p_2)}</b>${L(i)?.p90_mm ? ` · ${t("en el peor 10 %")} ${fmtLluvia(L(i).p90_mm)}` : ""}` },
  ];
  if (P.some((p) => p.racha)) {
    const g = P.flatMap((p) => [p.racha?.p50 ?? 0, p.racha?.p90 ?? 0]).map(cv.viento);
    defs.push({ title: t("Rachas: escenarios"), sub: `${U.viento} · ${t("mediana y 9 de cada 10 escenarios por debajo")}`, draw: "fan", tone: "fanw", lineCls: "ln w", H: 140, noPeaks: true,
      refs: [{ v: cv.viento(50), label: fmtViento(50) }, { v: cv.viento(70), label: fmtViento(70) }].filter((r) => r.v < Math.max(...g) * 1.4),
      range: () => [0, Math.max(...g, cv.viento(40))], mean: (i) => cv.viento(R(i)?.p50 ?? 0), min: (i) => cv.viento(R(i)?.p50 ?? 0), max: (i) => cv.viento(R(i)?.p90 ?? 0),
      tip: (i) => `${when(i)} · ${t("racha")} <b>${fmtViento(R(i)?.p50)}</b> · ${t("hasta")} ${fmtViento(R(i)?.p90)} ${t("en el peor 10 %")}${R(i)?.p_50 ? ` · ≥ ${fmtViento(50)}: <b>${pct(R(i).p_50)}</b>` : ""}` });
  }
  const centros = (ens.centros || []).map((c) => `<span>${esc(c.centro)} · ${c.miembros}</span>`).join("");
  sec.innerHTML = `<div class="label">${esc(t("Escenarios"))} <em>${esc(t("conjuntos de modelos"))} · ${ens.miembros} ${esc(t("escenarios"))}</em></div>
    <div id="esc-charts"></div>
    <div class="esc-leg"><span><i class="b"></i>${esc(t("banda: 8 de cada 10 escenarios"))}</span><span><i class="m"></i>${esc(t("mediana"))}</span><span><i class="g"></i>${esc(t("previsión de Guilda"))}</span><span><i class="p"></i>${esc(t("lluvia"))}</span><span><i class="p2"></i>${esc(t("2 mm o más"))}</span></div>
    <p class="esc-note">${esc(t(ens.metodo || ""))}</p><p class="esc-note esc-src">${centros}</p>`;
  renderCharts(sec.querySelector("#esc-charts"), P, defs, axisFor);
}

/* ---------- Transparencia del postproceso (en «Contraste de modelos») ---------- */
export function paintPost(box, pp, names = {}) {
  if (!box) return;
  if (!pp) { box.hidden = true; return; }
  box.hidden = false;
  if (pp.pausado) {
    box.innerHTML = `<h4><span class="tag pause">${esc(t("En pausa"))}</span>${esc(t("Corrección local de la temperatura"))}</h4><p>${esc(t(pp.metodo))}</p>`;
    return;
  }
  const filas = (pp.modelos || []).slice(0, 13), wmax = Math.max(1, ...filas.map((m) => m.peso || 1));
  const ctl = pp.control;
  box.innerHTML = `<h4><span class="tag">Guilda</span>${esc(t("Temperatura corregida con las estaciones de la zona"))}</h4><p>${esc(t(pp.metodo))}</p>
    ${ctl ? `<p style="margin-top:6px">${esc(t("Últimos 14 días: error medio de Guilda"))} <b class="num">±${esc(fmtDTemp(ctl.guilda, false))}</b> ${esc(t("frente a"))} <b class="num">±${esc(fmtDTemp(ctl.media, false))}</b> ${esc(t("de la media simple"))} (${ctl.n} ${esc(t("comparaciones"))}).</p>` : ""}
    <details style="margin-top:8px"><summary>${esc(t("Corrección y peso de cada modelo"))}</summary>
    <div class="pp-rows"><span class="h">${esc(t("Modelo"))}</span><span class="h">${esc(t("Corrección"))}</span><span class="h">${esc(t("Peso"))}</span>
    ${filas.map((m) => `<span>${esc(names[m.modelo] || m.etiqueta)}</span><span class="n">${m.correccion_c > 0 ? "+" : ""}${esc(fmtDTemp(m.correccion_c, false))}</span>
      <span class="n">${m.peso != null ? `${nf1.format(m.peso)}<i class="w" style="width:${Math.round((m.peso / wmax) * 42)}px"></i>` : "–"}</span>`).join("")}</div></details>`;
}

/* ---------- Pequeño resumen probabilista para la cabecera ---------- */
export function proxLluvia(ens) {
  const p = ens?.pasos?.slice(0, 8) || [];
  const hit = p.find((x) => (x.lluvia?.p_02 ?? 0) >= 50);
  return hit ? { hora: hit.time, p: hit.lluvia.p_02 } : null;
}
export { LOC };
