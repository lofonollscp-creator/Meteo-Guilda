"""Salida en directo (paquete Q, dic-2026): lo que necesita una Live Activity mientras estás fuera, en una sola consulta ligera.

Lluvia de la próxima hora (cada 15 min, de `ahora`), viento y rachas ahora, cuánta luz queda (puesta de sol calculada aquí, sin red),
avisos oficiales vigentes en el punto y una frase corta (≤ 60 caracteres) para la isla dinámica. Con `hasta`, si llegarás antes de
que anochezca. Reutiliza la caché de 10 min de `ahora`: refrescar cada pocos minutos apenas gasta cuota."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query, Request

from . import ahora as ahora_mod, astro, avisos as avisos_mod

router = APIRouter()
RACHA_ATENCION = 50
RACHA_PELIGRO = 75


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="minutes") if t else None


def luz(lat: float, lon: float, ahora: datetime) -> dict:
    """Salida y puesta de sol, fin del crepúsculo civil y minutos de luz que quedan. De noche (antes del alba o tras el crepúsculo)
    da la próxima salida y la puesta de ese día."""
    dia = ahora.date()
    alba, _, puesta = astro.sun_event(lat, lon, dia)
    _, _, civil = astro.sun_event(lat, lon, dia, -6.0)
    if civil and civil < ahora:
        dia += timedelta(days=1)
        alba, _, puesta = astro.sun_event(lat, lon, dia)
        _, _, civil = astro.sun_event(lat, lon, dia, -6.0)
    if alba and ahora < alba:
        return {"salida": _iso(alba), "puesta": _iso(puesta), "fin_crepusculo": _iso(civil), "minutos_luz": 0, "de_noche": True}
    mins = max(int((puesta - ahora).total_seconds() // 60), 0) if puesta else None
    return {"salida": _iso(alba), "puesta": _iso(puesta), "fin_crepusculo": _iso(civil), "minutos_luz": mins, "de_noche": False,
            "crepusculo": bool(puesta and puesta < ahora)}


def relevantes(avisos: list[dict]) -> list[dict]:
    """Fuera los avisos de nivel verde (Meteoalerta los publica como «Minor»: sin riesgo)."""
    return [a for a in avisos if str(a.get("severidad") or "").lower() != "minor" and "nivel verde" not in str(a.get("evento") or "").lower()]


def componer(ah: dict | None, sol: dict, avisos: list[dict], ahora: datetime, hasta: datetime | None = None) -> dict:
    """Estado de la salida: nivel (ok|atencion|peligro), frase corta, lluvia de la próxima hora, viento, luz y avisos."""
    act = (ah or {}).get("actual") or {}
    pasos = ((ah or {}).get("proximas_3h") or [])[:4]
    mm_1h = round(sum(p.get("mm") or 0 for p in pasos), 1)
    empieza = next((p["hora"] for p in pasos if (p.get("mm") or 0) >= ahora_mod.LLUVIA_MM), None)
    llueve = bool((ah or {}).get("llueve_segun_estaciones")) or bool(pasos and (pasos[0].get("mm") or 0) >= ahora_mod.LLUVIA_MM)
    racha = act.get("racha_kmh")
    nivel, motivos = 0, []
    if avisos:
        a = avisos[0]
        nivel = max(nivel, 2 if a.get("nivel", 1) >= 3 else 1)
        motivos.append(f"Aviso {a.get('color', 'amarillo')}: {a.get('evento') or 'fenómeno adverso'}")
    if racha is not None and racha >= RACHA_ATENCION:
        nivel = max(nivel, 2 if racha >= RACHA_PELIGRO else 1)
        motivos.append(f"Rachas de {round(racha)} km/h")
    if llueve:
        nivel = max(nivel, 1)
        motivos.append("Llueve ahora")
    elif empieza:
        nivel = max(nivel, 1)
        motivos.append(f"Lluvia hacia las {empieza}")
    m = sol.get("minutos_luz")
    if sol.get("de_noche") or sol.get("crepusculo"):
        motivos.append("Ya es de noche" if sol.get("de_noche") else "Está anocheciendo")
    elif m is not None and m <= 45:
        nivel = max(nivel, 1)
        motivos.append(f"Quedan {m} min de luz")
    llegada = None
    if hasta and sol.get("puesta"):
        p = datetime.fromisoformat(sol["puesta"])
        llegada = {"hasta": _iso(hasta), "con_luz": hasta <= p, "margen_min": int((p - hasta).total_seconds() // 60)}
        if not llegada["con_luz"]:
            nivel = max(nivel, 1)
            motivos.append("Llegarás de noche")
    corta = motivos[0] if motivos else ("Sin lluvia la próxima hora" if pasos else "Todo tranquilo")
    return {"nivel": ["ok", "atencion", "peligro"][nivel], "frase_corta": corta[:60], "motivos": motivos,
            "temp_c": act.get("temp_c"), "viento_kmh": act.get("viento_kmh"), "racha_kmh": racha,
            "lluvia": {"ahora": llueve, "proxima_hora_mm": mm_1h, "empieza": empieza, "frase": (ah or {}).get("frase"),
                       "pasos": [{"hora": p["hora"], "mm": p.get("mm")} for p in pasos]},
            "luz": sol, "llegada": llegada,
            "avisos": [{k: a.get(k) for k in ("evento", "nivel", "color", "hasta", "zona")} for a in avisos[:3]],
            "actualizado": _iso(ahora), "refrescar_en_min": 5 if nivel else 10,
            "fuente": "Lluvia cada 15 min (ICON-D2/AROME vía Open-Meteo) y estaciones cercanas; avisos de AEMET; sol calculado."}


@router.get("/api/salida/directo")
async def directo(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), hasta: datetime | None = None):
    """Salida en directo para la Live Activity: lluvia de la próxima hora, viento y rachas, luz que queda, avisos y una frase corta.
    Con `hasta` (ISO), dice si llegarás con luz."""
    from .main import H, limit
    if (round(lat, 2), round(lon, 2)) not in ahora_mod._cache:
        limit(request, "point")
    ahora = datetime.now(timezone.utc)
    if hasta and hasta.tzinfo is None:
        hasta = hasta.replace(tzinfo=timezone.utc)
    ah = await ahora_mod.obtener(H(request), lat, lon)
    try:
        av = relevantes(avisos_mod.para_punto(await avisos_mod.todos(H(request)), lat, lon)["avisos"])
    except Exception:  # noqa: BLE001
        av = []
    if ah is None and not av:
        raise HTTPException(502, "Fuente de datos no disponible ahora")
    return componer(ah, luz(lat, lon, ahora), av, ahora, hasta)
