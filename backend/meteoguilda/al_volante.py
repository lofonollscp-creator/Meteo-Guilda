"""Al volante (CarPlay y modo coche): un resumen corto para oír mientras se conduce y reglas para que el asistente hable en vez de escribir.

- GET /api/coche/resumen: lluvia de la próxima hora, rachas, avisos y, con `radio`, en qué FM se oye aquí; todo en una frase para leer en voz alta.
- `instrucciones_voz` y `para_voz` los usa el asistente cuando la app pide `modo: "voz"` o `"coche"` (CarPlay): respuestas de 2-3 frases,
  sin markdown ni tablas, y el contexto del modo coche (radio, ruta y próximo cambio de frecuencia).
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import ahora as ahora_mod, avisos as avisos_mod, radiodifusion
from .salida_directo import componer, luz, relevantes

router = APIRouter()


class CocheCtx(BaseModel):
    """Estado del modo coche que manda la app (todo opcional)."""
    radio: str | None = Field(None, max_length=60)
    ruta: str | None = Field(None, max_length=80)
    mhz: float | None = Field(None, ge=47, le=240)
    siguiente_mhz: float | None = Field(None, ge=47, le=240)
    siguiente_km: float | None = Field(None, ge=0, le=5000)
    rds: str | None = Field(None, max_length=16)
    dab: str | None = Field(None, max_length=8)


def instrucciones_voz(modo: str | None, coche: CocheCtx | None) -> str:
    """Texto que se añade al sistema del asistente en voz/CarPlay."""
    if modo not in ("voz", "coche"):
        return ""
    t = ("\n\nMODO VOZ: tu respuesta se leerá en voz alta" + (" mientras la persona CONDUCE (CarPlay)" if modo == "coche" else "") + ". "
         "Responde en 1 a 3 frases cortas (máximo 45 palabras), empezando por lo que importa. Sin markdown, listas, tablas, enlaces, emojis ni "
         "abreviaturas raras: escribe «kilómetros por hora», «grados», «megahercios»; horas como «a las 17:30». Nada que obligue a mirar la "
         "pantalla; si la respuesta pide mucho detalle, da lo esencial y di que el resto está en la app al parar. No propongas tareas largas.")
    if modo == "coche":
        t += " Si preguntan por la radio, prioriza la frecuencia que se oye donde está ahora y el próximo cambio."
    if coche and (coche.radio or coche.ruta):
        partes = []
        if coche.radio:
            partes.append(f"escucha {coche.radio}" + (f" en {coche.mhz:g} MHz" if coche.mhz else (f" en DAB+ bloque {coche.dab}" if coche.dab else ""))
                          + (f" (RDS «{coche.rds}»)" if coche.rds else ""))
        if coche.ruta:
            partes.append(f"va por la ruta «{coche.ruta}»")
        if coche.siguiente_mhz and coche.siguiente_km is not None:
            partes.append(f"el próximo cambio es a {coche.siguiente_mhz:g} MHz dentro de {coche.siguiente_km:.0f} km")
        t += "\nMODO COCHE activo: " + "; ".join(partes) + "."
    return t


_MD = [(re.compile(r"\*\*|__|`|^#+\s*", re.M), ""), (re.compile(r"\[([^\]]+)\]\([^)]+\)"), r"\1"), (re.compile(r"^\s*[-*•]\s+", re.M), ""),
       (re.compile(r"https?://\S+"), ""), (re.compile(r"\|"), ", "), (re.compile(r"[ \t]+"), " "), (re.compile(r"\s*\n+\s*"), " ")]
_UNIDADES = [(re.compile(r"(\d)\s?km/h\b"), r"\1 kilómetros por hora"), (re.compile(r"(\d)\s?MHz\b"), r"\1 megahercios"),
             (re.compile(r"(\d)\s?ºC|(\d)\s?°C"), lambda m: (m.group(1) or m.group(2)) + " grados"), (re.compile(r"(\d)\s?°"), r"\1 grados"),
             (re.compile(r"(\d)\s?mm\b"), r"\1 litros"), (re.compile(r"(\d)\s?km\b"), r"\1 kilómetros")]


def para_voz(texto: str, max_chars: int = 420) -> str:
    """Texto listo para leer en voz alta: sin markdown ni enlaces, unidades dichas enteras y cortado en una frase completa."""
    t = texto or ""
    for r, s in _MD:
        t = r.sub(s, t)
    for r, s in _UNIDADES:
        t = r.sub(s, t)
    t = t.strip()
    if len(t) > max_chars:
        corte = max(t.rfind(". ", 0, max_chars), t.rfind("? ", 0, max_chars), t.rfind("! ", 0, max_chars))
        t = t[: corte + 1] if corte > 60 else t[:max_chars].rsplit(" ", 1)[0] + "…"
    return t


def frase_radio(radio: str | None, lat: float, lon: float) -> dict | None:
    """Mejor frecuencia de esa radio aquí (FM que llega, si no probable, si no DAB+)."""
    if not radio:
        return None
    b = radiodifusion.buscar(radio, lat, lon, 150, 1)
    if not b.get("radios"):
        return {"radio": radio, "encontrada": False, "frase": f"No conozco ninguna radio llamada {radio}."}
    r = b["radios"][0]
    fm = next((x for x in r["fm"] if x["estado"] == "llega"), None) or next((x for x in r["fm"] if x["estado"] == "probable"), None)
    dab = next((x for x in r["dab"] if x["estado"] in ("llega", "probable")), None)
    if fm:
        frase = f"{r['radio']}: pon el {fm['mhz']:g}" + ("" if fm["estado"] == "llega" else ", probablemente") + "."
    elif dab:
        frase = f"{r['radio']} no llega en FM aquí; en DAB+ está en el bloque {dab['bloque']}."
    else:
        frase = f"{r['radio']} no tiene cobertura conocida aquí."
    return {"radio": r["radio"], "encontrada": True, "mhz": fm["mhz"] if fm else None, "rds": fm.get("rds") if fm else None,
            "estado": fm["estado"] if fm else None, "dab": dab["bloque"] if dab else None, "frase": frase}


def componer_resumen(salida: dict | None, radio: dict | None) -> dict:
    partes = []
    if salida:
        ll = salida.get("lluvia") or {}
        if ll.get("ahora"):
            partes.append("Está lloviendo donde estás.")
        elif ll.get("empieza"):
            partes.append(f"Lluvia hacia las {ll['empieza']}.")
        else:
            partes.append("Sin lluvia la próxima hora.")
        if (salida.get("racha_kmh") or 0) >= 50:
            partes.append(f"Rachas de {round(salida['racha_kmh'])} kilómetros por hora.")
        for a in (salida.get("avisos") or [])[:1]:
            partes.append(f"Aviso {a.get('color') or 'amarillo'} por {str(a.get('evento') or 'fenómeno adverso').lower()}.")
        if salida.get("temp_c") is not None:
            partes.append(f"{round(salida['temp_c'])} grados.")
    if radio:
        partes.append(radio["frase"])
    return {"frase": " ".join(partes) or "Sin datos ahora.", "nivel": (salida or {}).get("nivel", "ok"), "salida": salida, "radio": radio,
            "actualizado": datetime.now(timezone.utc).isoformat(timespec="minutes")}


@router.get("/api/coche/resumen")
async def resumen(request: Request, lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
                  radio: str | None = Query(None, max_length=60)):
    """Resumen al volante para oír en el coche (CarPlay): lluvia de la próxima hora, rachas fuertes, avisos y, con `radio`, en qué frecuencia
    se oye aquí. `frase` está lista para leer en voz alta."""
    from .main import H, limit
    if (round(lat, 2), round(lon, 2)) not in ahora_mod._cache:
        limit(request, "point")
    ahora = datetime.now(timezone.utc)
    ah = await ahora_mod.obtener(H(request), lat, lon)
    try:
        av = relevantes(avisos_mod.para_punto(await avisos_mod.todos(H(request)), lat, lon)["avisos"])
    except Exception:  # noqa: BLE001
        av = []
    rad = await asyncio.to_thread(frase_radio, radio, lat, lon) if radio else None
    if ah is None and not av and rad is None:
        raise HTTPException(502, "Fuente de datos no disponible ahora")
    salida = componer(ah, luz(lat, lon, ahora), av, ahora) if (ah is not None or av) else None
    return componer_resumen(salida, rad)
