"""Consumo de luz de casa por aparatos: cuánto gasta lo que tienes enchufado y cuánto te cuesta, con el precio de la luz (PVPC).

CATÁLOGO. Aparatos típicos con potencia y uso orientativos (nevera, lavadora, termo, coche eléctrico, emisora de HF…). Cada aparato se
calcula de una de dos formas:
  · por potencia: W × horas al día (+ espera: W en espera × resto del día), p. ej. la tele 100 W × 4 h;
  · por uso: kWh por uso × usos a la semana / 7, p. ej. la lavadora 0,9 kWh × 4 lavados.
Lo que digas (potencia, horas, usos, cantidad…) manda sobre lo del catálogo; un aparato que no está en el catálogo necesita su potencia
y horas (o kWh por uso y usos).

PRECIO. Media del PVPC de las próximas 24 h (solo España) o el precio que indiques (`precio_fijo`, p. ej. el de tu tarifa fija).
Sin ninguno, 0,15 €/kWh orientativo. Solo término de energía: sin término de potencia, impuestos ni alquiler de contador.

AHORRO. Lo que se puede mover de hora (lavadora, lavavajillas, secadora, termo, coche…) se calcula también en su bloque más barato
de las próximas 24 h: cuándo ponerlo y cuánto ahorrarías al mes respecto al precio medio."""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from . import db, energia
from .account import current

router = APIRouter()
PRECIO_ORIENTATIVO = 0.15
MAX_APARATOS = 60
DIAS_MES = 30

# id: (nombre, categoría, icono SF Symbols, potencia W, horas/día, espera W, kWh por uso, usos/semana, desplazable, duración h, alias)
_C = [
    ("nevera", "Nevera", "cocina", "refrigerator", 35, 24, 0, None, None, False, None, ["frigorifico", "frigo", "nevera combi", "refrigerador"]),
    ("congelador", "Congelador", "cocina", "snowflake", 30, 24, 0, None, None, False, None, ["arcon", "arcon congelador"]),
    ("lavadora", "Lavadora", "lavado", "washer", 2000, None, 0.5, 0.9, 4, True, 2, ["lavarropas"]),
    ("lavavajillas", "Lavavajillas", "cocina", "dishwasher", 1800, None, 0.5, 1.1, 5, True, 2, ["friegaplatos", "lavaplatos"]),
    ("secadora", "Secadora", "lavado", "dryer", 2500, None, 0.5, 2.5, 3, True, 2, ["secadora de ropa"]),
    ("horno", "Horno", "cocina", "oven", 2000, 0.4, 0, None, None, False, None, ["horno electrico"]),
    ("induccion", "Placa de inducción", "cocina", "cooktop", 1800, 0.7, 0, None, None, False, None, ["induccion", "placa", "fuegos", "cocina electrica"]),
    ("vitro", "Vitrocerámica", "cocina", "cooktop", 2000, 0.8, 0, None, None, False, None, ["vitroceramica", "vitro"]),
    ("microondas", "Microondas", "cocina", "microwave", 1000, 0.25, 2, None, None, False, None, ["micro"]),
    ("hervidor", "Hervidor de agua", "cocina", "cup.and.saucer", 2000, 0.1, 0, None, None, False, None, ["tetera electrica", "kettle"]),
    ("cafetera", "Cafetera", "cocina", "cup.and.saucer", 1000, 0.2, 1, None, None, False, None, ["nespresso", "cafetera electrica"]),
    ("tostadora", "Tostadora", "cocina", "flame", 900, 0.1, 0, None, None, False, None, []),
    ("tv", "Televisor", "ocio", "tv", 100, 4, 1, None, None, False, None, ["tele", "television", "televisor", "smart tv"]),
    ("consola", "Consola", "ocio", "gamecontroller", 150, 2, 1, None, None, False, None, ["playstation", "xbox", "ps5", "videoconsola"]),
    ("ordenador", "Ordenador de sobremesa", "oficina", "desktopcomputer", 150, 4, 2, None, None, False, None, ["pc", "ordenador", "torre", "sobremesa"]),
    ("portatil", "Portátil", "oficina", "laptopcomputer", 45, 5, 0.5, None, None, False, None, ["laptop", "portatil", "macbook"]),
    ("monitor", "Monitor", "oficina", "display", 30, 5, 0.5, None, None, False, None, ["pantalla"]),
    ("router", "Router wifi", "oficina", "wifi", 10, 24, 0, None, None, False, None, ["wifi", "fibra", "modem"]),
    ("movil", "Cargador de móvil", "oficina", "iphone", 10, 2, 0.1, None, None, False, None, ["cargador", "movil", "telefono"]),
    ("aire", "Aire acondicionado", "clima", "air.conditioner.horizontal", 1000, 4, 1, None, None, False, None,
     ["aire acondicionado", "split", "climatizador"]),
    ("bomba_calor", "Bomba de calor (calefacción)", "clima", "heat.waves", 1500, 5, 2, None, None, False, None,
     ["bomba de calor", "aerotermia", "calefaccion"]),
    ("radiador", "Radiador eléctrico", "clima", "heater.vertical", 1500, 4, 0, None, None, False, None,
     ["radiador", "estufa", "calefactor", "acumulador", "emisor termico"]),
    ("deshumidificador", "Deshumidificador", "clima", "humidity", 250, 4, 1, None, None, False, None, []),
    ("ventilador", "Ventilador", "clima", "fan", 50, 4, 0, None, None, False, None, []),
    ("termo", "Termo eléctrico", "agua", "drop.degreesign", 1500, 2.5, 0, None, None, True, 3, ["calentador", "termo", "agua caliente", "acs"]),
    ("coche", "Coche eléctrico", "movilidad", "car", 7400, None, 0, 10, 3, True, 4,
     ["coche electrico", "vehiculo electrico", "cargador del coche", "tesla", "wallbox"]),
    ("patinete", "Patinete o bici eléctrica", "movilidad", "scooter", 100, None, 0, 0.4, 5, True, 4, ["patinete", "bici electrica", "bicicleta electrica"]),
    ("plancha", "Plancha", "lavado", "tshirt", 2000, 0.15, 0, None, None, False, None, []),
    ("aspirador", "Aspirador", "limpieza", "fan", 1200, 0.2, 0, None, None, False, None, ["aspiradora", "roomba", "robot aspirador"]),
    ("secador_pelo", "Secador de pelo", "limpieza", "wind", 1800, 0.15, 0, None, None, False, None, ["secador"]),
    ("bombilla_led", "Bombilla LED", "luz", "lightbulb", 9, 5, 0, None, None, False, None, ["bombilla", "bombillas", "led", "luces", "luz"]),
    ("depuradora", "Depuradora de piscina", "exterior", "figure.pool.swim", 750, 6, 0, None, None, True, 6, ["piscina", "bomba de piscina"]),
    ("emisora_hf", "Emisora de HF (100 W)", "radio", "antenna.radiowaves.left.and.right", 60, 2, 1, None, None, False, None,
     ["emisora", "transceptor", "equipo de radio", "radio hf", "ic-7300", "fuente de alimentacion"]),
    ("lineal", "Amplificador lineal", "radio", "bolt", 1500, 0.3, 5, None, None, False, None, ["lineal", "amplificador"]),
    ("nas", "NAS o servidor en casa", "oficina", "externaldrive", 30, 24, 0, None, None, False, None, ["servidor", "raspberry", "nas"]),
]
APARATOS: dict[str, dict] = {
    c[0]: {"id": c[0], "nombre": c[1], "categoria": c[2], "icono": c[3], "potencia_w": c[4], "horas_dia": c[5], "standby_w": c[6],
           "kwh_uso": c[7], "usos_semana": c[8], "desplazable": c[9], "duracion_h": c[10], "alias": c[11]} for c in _C}


class AparatoIn(BaseModel):
    id: str | None = Field(None, max_length=40)
    nombre: str | None = Field(None, max_length=60)
    cantidad: int = Field(1, ge=1, le=50)
    potencia_w: float | None = Field(None, ge=0, le=25000)
    horas_dia: float | None = Field(None, ge=0, le=24)
    standby_w: float | None = Field(None, ge=0, le=200)
    kwh_uso: float | None = Field(None, ge=0, le=150)
    usos_semana: float | None = Field(None, ge=0, le=70)
    kwh_dia: float | None = Field(None, ge=0, le=300)          # si ya sabes lo que gasta al día
    desplazable: bool | None = None
    duracion_h: int | None = Field(None, ge=1, le=8)


class ConsumoIn(BaseModel):
    aparatos: list[AparatoIn] = Field(min_length=1, max_length=MAX_APARATOS)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    precio_fijo: float | None = Field(None, gt=0, le=2)        # €/kWh de tu tarifa, si no es el PVPC


class MisAparatos(BaseModel):
    aparatos: list[AparatoIn] = Field(max_length=MAX_APARATOS)


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s)).strip()


_INDICE: list[tuple[str, str]] = sorted(
    {(_norm(x), k) for k, a in APARATOS.items() for x in [k.replace("_", " "), a["nombre"], *a["alias"]]}, key=lambda t: -len(t[0]))


def buscar(texto: str | None) -> dict | None:
    """Aparato del catálogo por id, nombre o alias («la lavadora de 8 kg» → lavadora); el alias más largo que aparezca gana."""
    if not texto:
        return None
    t = _norm(texto)
    if t in APARATOS:
        return APARATOS[t]
    t2 = re.sub(r"s\b", "", t)                                   # plurales sencillos: «bombillas» → «bombilla»
    for alias, k in _INDICE:
        for cand in (t, t2):
            if cand == alias or re.search(rf"\b{re.escape(alias)}\b", cand):
                return APARATOS[k]
    return None


def resolver(a: dict) -> dict:
    """Aparato que dices + catálogo → aparato completo con su forma de cálculo. ValueError si falta lo necesario."""
    base = (APARATOS.get(a["id"]) if a.get("id") else None) or buscar(a.get("nombre")) or buscar(a.get("id"))
    r = {**(base or {}), **{k: v for k, v in a.items() if v is not None}}
    r["nombre"] = a.get("nombre") or (base or {}).get("nombre") or a.get("id") or "Aparato"
    r["id"] = base["id"] if base else None
    r.setdefault("icono", "powerplug")
    r.setdefault("categoria", "otros")
    r["cantidad"] = int(a.get("cantidad") or 1)
    # por uso si lo es en el catálogo (o das kWh/uso y usos) y no has dado tú horas al día
    uso = r.get("kwh_uso") is not None and r.get("usos_semana") is not None and a.get("horas_dia") is None
    if a.get("kwh_dia") is not None:
        r["modo"] = "dia"
    elif uso:
        r["modo"] = "uso"
    elif r.get("potencia_w") is not None and r.get("horas_dia") is not None:
        r["modo"] = "potencia"
    elif r.get("potencia_w") is not None and r.get("kwh_uso") is None and a.get("usos_semana") is not None:
        raise ValueError(f"Indica cuántas horas al día usas «{r['nombre']}» (o los kWh por uso)")
    else:
        raise ValueError(f"Falta la potencia (W) y las horas al día de «{r['nombre']}»")
    r.setdefault("standby_w", 0)
    r["desplazable"] = bool(r.get("desplazable"))
    r["duracion_h"] = int(r.get("duracion_h") or (max(1, min(8, round(r["horas_dia"]))) if r.get("horas_dia") else 2))
    return r


def kwh_dia(r: dict) -> tuple[float, str]:
    """kWh al día del aparato (con su cantidad) y la suposición en texto."""
    n = r["cantidad"]
    pre = f"{n} × " if n > 1 else ""
    sb = r.get("standby_w") or 0
    if r["modo"] == "dia":
        return n * r["kwh_dia"], f"{pre}{_n(r['kwh_dia'])} kWh/día"
    if r["modo"] == "uso":
        k = n * (r["kwh_uso"] * r["usos_semana"] / 7 + sb * 24 / 1000)
        return k, f"{pre}{_n(r['kwh_uso'])} kWh × {_n(r['usos_semana'])} usos/semana" + (f" + {_n(sb)} W en espera" if sb else "")
    h = r["horas_dia"]
    k = n * (r["potencia_w"] * h / 1000 + sb * max(0.0, 24 - h) / 1000)
    return k, f"{pre}{_n(r['potencia_w'])} W × {_n(h)} h/día" + (f" + {_n(sb)} W en espera" if sb and h < 24 else "")


def _n(x: float) -> str:
    return f"{x:g}".replace(".", ",")


def _eur(x: float) -> str:
    return f"{x:.2f}".replace(".", ",")


def precio_referencia(lista: list[dict] | None, ahora: datetime, precio_fijo: float | None, espana: bool) -> dict:
    """Precio con el que se calcula: tu precio fijo, la media del PVPC de las próximas 24 h o el orientativo. Con PVPC, también las horas."""
    if precio_fijo:
        return {"eur_kwh": round(precio_fijo, 4), "fuente": "tu precio fijo", "horas": []}
    if espana and lista:
        hs = energia.proximas(lista, ahora)["horas"][:24]
        if hs:
            return {"eur_kwh": round(sum(x["eur_kwh"] for x in hs) / len(hs), 4), "fuente": "PVPC, media de las próximas 24 h", "horas": hs}
    return {"eur_kwh": PRECIO_ORIENTATIVO, "fuente": "orientativo (sin PVPC: fuera de España o no disponible)", "horas": []}


def calcular(aparatos: list[dict], precio: dict) -> dict:
    """Desglose por aparato, total al día y al mes (30 días), lo que se ahorra moviendo lo desplazable a su bloque más barato y una frase."""
    p = precio["eur_kwh"]
    filas, errores = [], []
    for a in aparatos:
        try:
            r = resolver(a)
        except ValueError as e:
            errores.append(str(e))
            continue
        k, sup = kwh_dia(r)
        fila = {"id": r["id"], "nombre": r["nombre"], "icono": r["icono"], "categoria": r["categoria"], "cantidad": r["cantidad"],
                "kwh_dia": round(k, 3), "kwh_mes": round(k * DIAS_MES, 1), "eur_dia": round(k * p, 3), "eur_mes": round(k * p * DIAS_MES, 2),
                "suposicion": sup, "desplazable": r["desplazable"], "mejor": None}
        if r["desplazable"] and precio["horas"] and k > 0:
            b = energia.bloque_mas_barato(precio["horas"], r["duracion_h"], 24)
            if b and b["eur_kwh"] < p:
                fila["mejor"] = {**b, "duracion_h": r["duracion_h"], "eur_mes": round(k * b["eur_kwh"] * DIAS_MES, 2),
                                 "ahorro_mes_eur": round(k * (p - b["eur_kwh"]) * DIAS_MES, 2)}
        filas.append(fila)
    if not filas:
        raise ValueError(errores[0] if errores else "Indica al menos un aparato")
    tot = sum(f["kwh_dia"] for f in filas)
    for f in filas:
        f["pct"] = round(100 * f["kwh_dia"] / tot) if tot else 0
    filas.sort(key=lambda f: -f["kwh_dia"])
    eur_mes = sum(f["eur_mes"] for f in filas)
    ahorro = sum((f["mejor"] or {}).get("ahorro_mes_eur", 0) for f in filas)
    total = {"kwh_dia": round(tot, 2), "kwh_mes": round(tot * DIAS_MES), "eur_dia": round(tot * p, 2), "eur_mes": round(eur_mes, 2),
             "eur_mes_optimizado": round(eur_mes - ahorro, 2), "ahorro_mes_eur": round(ahorro, 2), "eur_ano": round(eur_mes * 365 / DIAS_MES)}
    return {"aparatos": filas, "total": total, "precio": {k: v for k, v in precio.items() if k != "horas"},
            "mayor": filas[0]["nombre"] if tot else None, "avisos": errores, "frase": frase(filas, total, precio)}


def frase(filas: list[dict], total: dict, precio: dict) -> str:
    t = (f"Lo que me has dicho gasta unos {_n(round(total['kwh_dia'], 1))} kWh al día ({total['kwh_mes']} kWh al mes): "
         f"~{_eur(total['eur_mes'])} € al mes de energía a {precio['eur_kwh']:.3f} €/kWh ({precio['fuente']})".replace(".", ",", 1) + ".")
    if filas and total["kwh_dia"]:
        f = filas[0]
        t += f" Lo que más gasta: {f['nombre'].lower() if f['id'] else f['nombre']} ({f['pct']} %, ~{_eur(f['eur_mes'])} €/mes)."
    mov = [f for f in filas if f["mejor"]]
    if mov:
        m = max(mov, key=lambda f: f["mejor"]["ahorro_mes_eur"])
        t += (f" Moviendo {m['nombre'].lower() if m['id'] else m['nombre']} a las {m['mejor']['desde'][11:16]} "
              f"y lo demás que se puede mover a sus horas baratas ahorrarías ~{_eur(total['ahorro_mes_eur'])} € al mes.")
    return t + " Sin término de potencia ni impuestos."


async def _precio(request: Request, lat: float | None, lon: float | None, precio_fijo: float | None) -> dict:
    espana = lat is None or lon is None or energia.en_espana(lat, lon)        # sin lugar: el PVPC (la app es de aquí)
    lista = None if precio_fijo or not espana else await energia.precios(request.app.state.http)
    return precio_referencia(lista, datetime.now(timezone.utc), precio_fijo, espana)


def _sin_nulos(xs: list[AparatoIn]) -> list[dict]:
    return [{k: v for k, v in x.model_dump().items() if v is not None} for x in xs]


# ---------- guardado (cuenta) ----------
def mios(sub: str) -> list[dict]:
    with db.pool().connection() as con:
        r = con.execute("SELECT lista FROM energia_aparatos WHERE sub = %s", [sub]).fetchone()
    return r["lista"] if r else []


def borrar_de(sub: str) -> int:
    with db.pool().connection() as con:
        return con.execute("DELETE FROM energia_aparatos WHERE sub = %s", [sub]).rowcount


def de_persona(sub: str) -> list[dict]:
    return mios(sub)


# ---------- API ----------
@router.get("/api/energia/aparatos")
def catalogo():
    """Catálogo de aparatos con potencia y uso orientativos (los que el cálculo reconoce por nombre o alias)."""
    return {"aparatos": list(APARATOS.values()), "precio_orientativo_eur_kwh": PRECIO_ORIENTATIVO,
            "nota": "Valores típicos: cambia potencia, horas o usos por los tuyos si los sabes (la etiqueta energética da los kWh por uso o al año)."}


@router.post("/api/energia/consumo")
async def consumo(request: Request, b: ConsumoIn):
    """Cuánto gastan tus aparatos (kWh/día y /mes) y cuánto cuestan (€/mes) con el PVPC de las próximas 24 h o tu precio fijo,
    con el desglose por aparato y cuándo poner lo que se puede mover de hora (y lo que ahorrarías)."""
    from .main import limit
    limit(request, "point")
    p = await _precio(request, b.lat, b.lon, b.precio_fijo)
    try:
        return {**calcular(_sin_nulos(b.aparatos), p),
                "nota": "Orientativo: potencias y usos típicos salvo los que indiques. Solo término de energía (sin potencia contratada, impuestos ni contador)."}
    except ValueError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/api/energia/aparatos/mios")
def ver_mios(request: Request):
    """Tus aparatos guardados (o [])."""
    return {"aparatos": mios(current(request)["sub"])}


@router.put("/api/energia/aparatos/mios")
def guardar_mios(request: Request, b: MisAparatos):
    """Guarda tu lista de aparatos (sustituye la anterior; como mucho 60). Cada uno debe poder calcularse."""
    sub = current(request)["sub"]
    lista = _sin_nulos(b.aparatos)
    for a in lista:
        try:
            resolver(a)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
    with db.pool().connection() as con:
        con.execute("INSERT INTO energia_aparatos (sub, lista) VALUES (%s, %s) ON CONFLICT (sub) DO UPDATE SET lista = EXCLUDED.lista, actualizada = now()",
                    [sub, json.dumps(lista)])
    return {"aparatos": lista}


@router.delete("/api/energia/aparatos/mios", status_code=204)
def borrar_mios(request: Request):
    borrar_de(current(request)["sub"])


@router.get("/api/energia/consumo/mio")
async def consumo_mio(request: Request, precio_fijo: float | None = None):
    """El cálculo de /api/energia/consumo con tus aparatos guardados (y el lugar de tus placas, si lo tienes)."""
    from .main import limit
    limit(request, "point")
    sub = current(request)["sub"]
    lista = mios(sub)
    if not lista:
        raise HTTPException(404, "No tienes aparatos guardados: usa PUT /api/energia/aparatos/mios")
    if precio_fijo is not None and not 0 < precio_fijo <= 2:
        raise HTTPException(422, "El precio fijo debe estar entre 0 y 2 €/kWh")
    inst = energia.guardada(sub) or {}
    p = await _precio(request, inst.get("lat"), inst.get("lon"), precio_fijo)
    return {**calcular(lista, p), "nota": "Orientativo: solo término de energía (sin potencia contratada, impuestos ni contador)."}
