// Capa de radar de precipitación en el mapa (dic-2026): imágenes de RainViewer de las 2 últimas horas, servidas por /api/radar (el navegador
// no habla con terceros). Botón propio en el mapa; al activarlo se anima en bucle y se puede parar en una imagen. Se recuerda si estaba activo.
import { api, LS, LOC, t, lang } from "./util.js";

const OPAC = 0.72, PASO_MS = 650, PAUSA_FIN_MS = 1800, REFRESCO_MS = 5 * 60 * 1000;

export function addRadar(map) {
  let on = false, frames = [], k = 0, timer = null, playing = true, refresh = null;
  const box = document.createElement("div");
  box.className = "maplibregl-ctrl maplibregl-ctrl-group radar-ctl";
  box.innerHTML = `<button type="button" class="radar-btn" aria-pressed="false" title="${t("Radar de lluvia (últimas 2 h)")}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3a9 9 0 1 0 9 9"/><path d="M12 7a5 5 0 1 0 5 5"/><path d="M12 12 19 5"/><circle cx="12" cy="12" r="1.3"/></svg><span>${t("Radar")}</span></button>`;
  const bar = document.createElement("div");
  bar.className = "radar-bar"; bar.hidden = true;
  bar.innerHTML = `<button type="button" class="rb-play" aria-label="${t("Pausar")}"></button><input type="range" min="0" max="0" value="0" aria-label="${t("Imagen de radar")}"><span class="rb-t" aria-live="off"></span><a href="https://www.rainviewer.com/" target="_blank" rel="noopener" class="rb-src">RainViewer</a>`;
  map.getContainer().appendChild(bar);
  const btn = box.querySelector("button"), slider = bar.querySelector("input"), label = bar.querySelector(".rb-t"), play = bar.querySelector(".rb-play");
  const id = (f) => `radar-${f}`;
  const hora = (f) => new Date(f * 1000).toLocaleTimeString(LOC, { hour: "2-digit", minute: "2-digit" });
  const hace = (f) => { const m = Math.round((Date.now() / 1000 - f) / 60); return m <= 5 ? t("ahora") : lang === "en" ? `${m} min ago` : `hace ${m} min`; };
  const setPlay = () => { play.innerHTML = playing ? '<svg viewBox="0 0 24 24"><path d="M8 5v14M16 5v14"/></svg>' : '<svg viewBox="0 0 24 24"><path d="M7 5l12 7-12 7Z"/></svg>'; play.setAttribute("aria-label", t(playing ? "Pausar" : "Reproducir")); };

  function show(i) {
    k = i;
    frames.forEach((f, j) => { if (map.getLayer(id(f))) map.setPaintProperty(id(f), "raster-opacity", j === i ? OPAC : 0); });
    slider.value = String(i);
    if (frames[i]) label.textContent = `${hora(frames[i])} · ${hace(frames[i])}`;
  }
  function tick() {
    clearTimeout(timer);
    if (!on || !playing || !frames.length) return;
    const next = (k + 1) % frames.length;
    show(next);
    timer = setTimeout(tick, next === frames.length - 1 ? PAUSA_FIN_MS : PASO_MS);
  }
  function addLayers() {
    const before = map.getLayer("st") ? "st" : undefined;
    frames.forEach((f) => {
      if (map.getSource(id(f))) return;
      map.addSource(id(f), { type: "raster", tiles: [`${location.origin}/api/radar/${f}/{z}/{x}/{y}.png`], tileSize: 256, maxzoom: 7,
        attribution: "<a href='https://www.rainviewer.com/' target='_blank' rel='noopener'>RainViewer</a>" });
      map.addLayer({ id: id(f), type: "raster", source: id(f), paint: { "raster-opacity": 0, "raster-fade-duration": 0, "raster-resampling": "linear" } }, before);
    });
  }
  function removeLayers(keep = []) {
    for (const l of map.getStyle()?.layers || []) if (l.id.startsWith("radar-") && !keep.includes(l.id)) map.removeLayer(l.id);
    for (const s of Object.keys(map.getStyle()?.sources || {})) if (s.startsWith("radar-") && !keep.includes(s)) map.removeSource(s);
  }
  async function load() {
    let r; try { r = await api("/api/radar"); } catch { r = null; }
    if (!on) return;
    const nuevos = r?.frames || [];
    if (!nuevos.length) { label.textContent = t("Radar no disponible ahora"); bar.hidden = false; return; }
    removeLayers(nuevos.map(id));
    frames = nuevos;
    addLayers();
    slider.max = String(frames.length - 1);
    bar.hidden = false;
    show(frames.length - 1);
    timer = setTimeout(tick, PAUSA_FIN_MS);
  }
  function set(v) {
    on = v; btn.setAttribute("aria-pressed", String(v)); LS.set("mg-radar", v);
    clearTimeout(timer); clearInterval(refresh);
    if (v) { load(); refresh = setInterval(load, REFRESCO_MS); }
    else { bar.hidden = true; removeLayers(); frames = []; }
  }
  btn.addEventListener("click", () => set(!on));
  play.addEventListener("click", () => { playing = !playing; setPlay(); if (playing) tick(); else clearTimeout(timer); });
  slider.addEventListener("input", () => { playing = false; setPlay(); clearTimeout(timer); show(+slider.value); });
  setPlay();
  // Viento en los lugares principales (datos ya calculados por la app; sin consultas nuevas a los modelos): flecha hacia donde sopla y km/h
  const vbtn = document.createElement("button");
  vbtn.type = "button"; vbtn.className = "radar-btn"; vbtn.setAttribute("aria-pressed", "false"); vbtn.title = t("Viento en los lugares principales");
  vbtn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8h11a3 3 0 1 0-3-3M3 12h15a3 3 0 1 1-3 3M3 16h8"/></svg><span>${t("Viento")}</span>`;
  box.appendChild(vbtn);
  let flechas = [];
  async function viento(v) {
    vbtn.setAttribute("aria-pressed", String(v)); LS.set("mg-viento", v);
    flechas.forEach((m) => m.remove()); flechas = [];
    if (!v) return;
    let ps; try { ps = await api("/api/places"); } catch { return; }
    for (const p of ps) {
      const n = p.now; if (!n || n.wind_dir == null) continue;
      const e = document.createElement("div");
      e.className = "wind-pin"; e.title = `${p.name}: ${n.wind_kmh} km/h`;
      e.innerHTML = `<svg viewBox="0 0 24 24" style="transform:rotate(${(n.wind_dir + 180) % 360}deg)" aria-hidden="true"><path d="M12 3l5 11-5-3-5 3z"/></svg><b>${n.wind_kmh}</b>`;
      flechas.push(new maplibregl.Marker({ element: e, anchor: "center", offset: [0, 26] }).setLngLat([p.lon, p.lat]).addTo(map));
    }
  }
  vbtn.addEventListener("click", () => viento(vbtn.getAttribute("aria-pressed") !== "true"));
  if (LS.get("mg-viento", false)) viento(true);
  map.addControl({ onAdd: () => box, onRemove: () => box.remove() }, "top-right");
  if (LS.get("mg-radar", false)) set(true);
}
