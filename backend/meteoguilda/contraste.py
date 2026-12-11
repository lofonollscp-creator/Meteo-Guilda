"""Contraste entre la previsión de los modelos y lo que miden AHORA las estaciones reales cercanas (APRS, METAR, XEMA).

Los modelos dan una media y un rango; las estaciones dicen si esa media encaja con la realidad de hoy en la zona. Si discrepan, la confianza de
las primeras horas baja y la IA lo ve. No se «corrigen» las cifras de los modelos: se muestran las dos cosas, para que se vea qué manda.
"""
from __future__ import annotations

import statistics

RADIO_KM = 30            # más lejos, la estación ya no representa el punto
UMBRALES = {"temp": (1.5, 3.0), "viento": (8, 15)}     # (acuerdo alto, acuerdo medio) en °C y km/h
ORDEN = ["alto", "medio", "bajo"]


def _par(estaciones: list[dict], clave: str, modelo: float | None, tipo: str) -> dict | None:
    xs = [s[clave] for s in estaciones if s.get(clave) is not None]
    if not xs or modelo is None:
        return None
    obs = statistics.median(xs)
    dif = round(obs - modelo, 1)
    lo, med = UMBRALES[tipo]
    return {"obs": round(obs, 1), "modelo": round(modelo, 1), "dif": dif, "acuerdo": "alto" if abs(dif) <= lo else "medio" if abs(dif) <= med else "bajo", "n": len(xs)}


ALT_MAX_M = 350          # estaciones a más diferencia de altitud con el punto no lo representan (cumbre, fondo de valle)
GRADIENTE_C_M = 0.0065


def cercanas(ctx: dict) -> list[dict]:
    """Estaciones a ≤ RADIO_KM, sin las de altitud muy distinta y con la temperatura llevada a la altitud del punto (si se conocen las dos)."""
    elev = (ctx.get("ubicacion") or {}).get("altitud_m")
    out = []
    for s in ctx.get("estaciones_cercanas") or []:
        if (s.get("dist_km") or 0) > RADIO_KM:
            continue
        alt = s.get("alt_m")
        if elev is not None and alt is not None:
            if abs(alt - elev) > ALT_MAX_M:
                continue
            if s.get("temp_c") is not None:
                s = {**s, "temp_c": round(s["temp_c"] + GRADIENTE_C_M * (alt - elev), 1)}
        out.append(s)
    return out


def contrastar(ctx: dict) -> dict | None:
    """None si no hay estaciones cercanas o datos de los modelos."""
    tramos = ctx.get("tramos") or []
    cerca = cercanas(ctx)
    if not tramos or not cerca:
        return None
    t0 = tramos[0]
    temp = _par(cerca, "temp_c", (t0.get("temp_c") or {}).get("mean"), "temp")
    viento = _par(cerca, "viento_kmh", (t0.get("viento_kmh") or {}).get("mean"), "viento")
    partes = [p for p in (temp, viento) if p]
    if not partes:
        return None
    acuerdo = max((p["acuerdo"] for p in partes), key=ORDEN.index)
    fuentes = sorted({s.get("fuente", "APRS") for s in cerca})
    txt = {"alto": "Las estaciones reales coinciden con los modelos.",
           "medio": "Las estaciones reales se desvían algo de los modelos: fíate algo menos de las primeras horas.",
           "bajo": "Las estaciones reales se desvían claramente de los modelos: manda lo observado en las próximas horas."}[acuerdo]
    return {"estaciones": len(cerca), "fuentes": fuentes, "temp": temp, "viento": viento, "acuerdo": acuerdo, "nota": txt}


# Ajuste de las primeras horas con lo medido ahora (temperatura): la diferencia entre estaciones y modelos se suma y se va apagando
AJUSTE_SEMIVIDA_H = 2.0     # a las 2 h queda la mitad, a las 6 h un octavo
AJUSTE_MAX_C = 3.0          # diferencias mayores suelen ser cosa de la estación (altitud, exposición), no del modelo
AJUSTE_MIN_C = 0.5
AJUSTE_DISPERSION_MAX_C = 2.0   # las estaciones tienen que estar de acuerdo entre ellas


def ajustar_primeras_horas(ctx: dict, c: dict) -> dict | None:
    """Corrige la temperatura media de los primeros tramos con la diferencia estaciones − modelos, que se apaga con el tiempo (semivida
    AJUSTE_SEMIVIDA_H, desde la mitad de cada tramo). Solo con ≥ 2 estaciones que coinciden entre sí y una diferencia entre AJUSTE_MIN_C y
    AJUSTE_MAX_C. Devuelve lo aplicado o None."""
    t = c.get("temp")
    if not t or t["n"] < 2 or not AJUSTE_MIN_C <= abs(t["dif"]) <= AJUSTE_MAX_C:
        return None
    cerca = [s["temp_c"] for s in cercanas(ctx) if s.get("temp_c") is not None]
    if len(cerca) < 2 or max(cerca) - min(cerca) > AJUSTE_DISPERSION_MAX_C:
        return None
    tramos = ctx.get("tramos") or []
    paso = 3.0
    if len(tramos) >= 2:
        try:
            from datetime import datetime
            paso = max(1.0, (datetime.fromisoformat(tramos[1]["time"]) - datetime.fromisoformat(tramos[0]["time"])).total_seconds() / 3600)
        except (KeyError, ValueError):
            pass
    hechos = []
    for i, r in enumerate(tramos):
        f = 0.5 ** ((i + 0.5) * paso / AJUSTE_SEMIVIDA_H)
        if f < 0.05:
            break
        tc = r.get("temp_c")
        if not tc or tc.get("mean") is None:
            continue
        d = round(t["dif"] * f, 1)
        if d:
            tc["mean"] = round(tc["mean"] + d, 1)
            tc["min"], tc["max"] = min(tc.get("min", tc["mean"]), tc["mean"]), max(tc.get("max", tc["mean"]), tc["mean"])
            tc["ajuste_obs_c"] = d
            hechos.append(r["time"])
    if not hechos:
        return None
    return {"dif_c": t["dif"], "tramos": hechos, "semivida_h": AJUSTE_SEMIVIDA_H,
            "nota": f"Temperatura de las primeras horas ajustada a lo que miden ahora {t['n']} estaciones cercanas ({t['dif']:+.1f} °C, el ajuste se apaga en unas horas)."}


def aplicar(ctx: dict) -> dict:
    """Añade `contraste` al contexto, ajusta la temperatura de las primeras horas a lo medido y rebaja su confianza si las estaciones no
    encajan con los modelos."""
    c = contrastar(ctx)
    if not c:
        return ctx
    ctx["contraste"] = c
    aj = ajustar_primeras_horas(ctx, c)
    if aj:
        c["ajuste"] = aj
    if c["acuerdo"] != "alto":
        baja = {"alta": "media", "media": "baja"} if c["acuerdo"] == "medio" else {"alta": "baja", "media": "baja"}
        for r in ctx["tramos"][:3]:
            r["confianza"] = baja.get(r.get("confianza"), r.get("confianza"))
    return ctx
