"""Herramientas de radio (dic-2026): perfil de un enlace punto a punto y calculadoras.

- Perfil: terreno (DEM de Open-Meteo) con la curvatura de la Tierra (k = 4/3), línea de vista, 1.ª zona de Fresnel, despeje mínimo,
  pérdida en espacio libre, pérdida por difracción en el obstáculo peor (filo de cuchillo, ITU-R P.526) y balance del enlace.
- Calculadoras: longitud de antena, W↔dBm y PRA (potencia radiada aparente), pérdida de cable, ROE, horizonte radio y espacio libre.
Todo es orientativo: no tiene en cuenta vegetación, edificios, reflexiones ni propagación troposférica."""
from __future__ import annotations

import math

C = 299_792_458.0
R_KM = 6371.0
K_DEF = 4 / 3

# Atenuación típica (dB/100 m) a 10, 50, 145, 435, 1296 MHz (hojas de fabricante, redondeado)
CABLES: dict[str, tuple[str, list[float]]] = {
    "rg58": ("RG-58", [4.6, 10.8, 19.0, 35.0, 64.0]),
    "rg8x": ("RG-8X (mini-8)", [3.6, 8.2, 14.0, 26.0, 48.0]),
    "rg213": ("RG-213", [2.2, 4.8, 8.5, 16.0, 31.0]),
    "h155": ("H155", [2.4, 5.0, 8.9, 15.8, 28.5]),
    "aircell7": ("Aircell 7", [1.8, 3.9, 6.9, 12.2, 21.5]),
    "ecoflex10": ("Ecoflex 10", [1.2, 2.6, 4.8, 8.9, 15.8]),
    "lmr400": ("LMR-400", [1.3, 2.9, 5.0, 8.9, 15.7]),
    "ecoflex15": ("Ecoflex 15", [0.8, 1.8, 3.3, 5.9, 10.5]),
}
_F_CABLE = [10, 50, 145, 435, 1296]


# ---------- básicos ----------
def lambda_m(freq_mhz: float) -> float:
    return C / (freq_mhz * 1e6)


def fspl_db(d_km: float, freq_mhz: float) -> float:
    """Pérdida en espacio libre (dB)."""
    return 20 * math.log10(max(d_km, 1e-3)) + 20 * math.log10(freq_mhz) + 32.44


def w_a_dbm(w: float) -> float:
    return 10 * math.log10(w * 1000)


def dbm_a_w(dbm: float) -> float:
    return 10 ** (dbm / 10) / 1000


def horizonte_km(h_m: float, k: float = K_DEF) -> float:
    """Distancia al horizonte radio desde h metros (con refracción estándar)."""
    return math.sqrt(2 * k * R_KM * max(h_m, 0) / 1000)


def fresnel_m(d1_km: float, d2_km: float, freq_mhz: float) -> float:
    """Radio de la 1.ª zona de Fresnel (m) a d1 de un extremo y d2 del otro."""
    d = d1_km + d2_km
    return math.sqrt(lambda_m(freq_mhz) * d1_km * d2_km * 1000 / d) if d > 0 and d1_km > 0 and d2_km > 0 else 0.0


def difraccion_db(v: float) -> float:
    """Pérdida por difracción en filo de cuchillo J(v) (ITU-R P.526-15, ec. 31); 0 si v ≤ −0,78."""
    if v <= -0.78:
        return 0.0
    return 6.9 + 20 * math.log10(math.sqrt((v - 0.1) ** 2 + 1) + v - 0.1)


def cable_db(tipo: str, metros: float, freq_mhz: float) -> float | None:
    """Pérdida del cable (dB) interpolando en log-log la tabla de fabricante."""
    c = CABLES.get((tipo or "").lower().replace("-", "").replace(" ", ""))
    if not c:
        return None
    ts = c[1]
    f = min(max(freq_mhz, _F_CABLE[0]), _F_CABLE[-1])
    for i in range(len(_F_CABLE) - 1):
        f0, f1 = _F_CABLE[i], _F_CABLE[i + 1]
        if f0 <= f <= f1:
            t = (math.log(f) - math.log(f0)) / (math.log(f1) - math.log(f0))
            a = math.exp(math.log(ts[i]) + t * (math.log(ts[i + 1]) - math.log(ts[i])))
            return round(a * metros / 100, 2)
    return None


# ---------- perfil de enlace ----------
def perfil(dists_km: list[float], suelo_m: list[float], h1: float, h2: float, freq_mhz: float, k: float = K_DEF) -> dict:
    """Perfil del enlace: terreno con abultamiento por curvatura, línea de vista, Fresnel y el obstáculo peor.
    dists_km empieza en 0 (extremo A) y acaba en la distancia total (extremo B)."""
    d = dists_km[-1]
    a_m, b_m = suelo_m[0] + h1, suelo_m[-1] + h2
    puntos, peor = [], None
    for x, g in zip(dists_km, suelo_m):
        bulto = x * (d - x) * 1000 / (2 * k * R_KM)            # m (x y d en km)
        terreno = g + bulto
        los = a_m + (b_m - a_m) * (x / d if d else 0)
        f1 = fresnel_m(x, d - x, freq_mhz)
        despeje = los - terreno
        puntos.append({"km": round(x, 3), "suelo_m": round(g, 1), "terreno_m": round(terreno, 1), "visual_m": round(los, 1),
                       "fresnel_m": round(f1, 1), "despeje_m": round(despeje, 1)})
        if 0 < x < d and f1 > 0:
            v = -despeje * math.sqrt(2) / f1                    # parámetro de Fresnel-Kirchhoff (h·√(2/(λ d1 d2/d)) = √2·h/F1)
            if peor is None or v > peor["v"]:
                peor = {"km": round(x, 2), "v": v, "despeje_m": round(despeje, 1), "fresnel_pct": round(100 * despeje / f1)}
    perdida_dif = difraccion_db(peor["v"]) if peor else 0.0
    libre_fresnel = min((p["despeje_m"] / p["fresnel_m"] for p in puntos if p["fresnel_m"] > 0), default=1)
    if peor:
        peor["v"] = round(peor["v"], 2)
    return {"distancia_km": round(d, 2), "puntos": puntos, "obstaculo": peor,
            "linea_de_vista": all(p["despeje_m"] >= 0 for p in puntos[1:-1]),
            "fresnel_libre_pct": round(100 * max(min(libre_fresnel, 1), -9.99)),
            "perdida_espacio_libre_db": round(fspl_db(d, freq_mhz), 1), "perdida_difraccion_db": round(perdida_dif, 1)}


def balance(p: dict, pot_w: float = 5, gan_tx_dbi: float = 2.15, gan_rx_dbi: float = 2.15, cables_db: float = 0, sens_dbm: float = -118) -> dict:
    """Potencia recibida y margen sobre la sensibilidad. Margen ≥ 10 dB: buen enlace; 0–10: justo; < 0: no llega."""
    rx = w_a_dbm(pot_w) + gan_tx_dbi + gan_rx_dbi - cables_db - p["perdida_espacio_libre_db"] - p["perdida_difraccion_db"]
    margen = rx - sens_dbm
    veredicto = "bueno" if margen >= 10 else "justo" if margen >= 0 else "no_llega"
    return {"potencia_rx_dbm": round(rx, 1), "sensibilidad_dbm": sens_dbm, "margen_db": round(margen, 1), "veredicto": veredicto}


def frase_enlace(p: dict, b: dict) -> str:
    obs = p.get("obstaculo") or {}
    if p["linea_de_vista"] and p["fresnel_libre_pct"] >= 60:
        vista = "hay línea de vista limpia"
    elif p["linea_de_vista"]:
        vista = f"hay línea de vista, pero el terreno a {obs.get('km', 0):.1f} km invade la zona de Fresnel".replace(".", ",")
    else:
        vista = f"un obstáculo a {obs.get('km', 0):.1f} km tapa la línea de vista (−{p['perdida_difraccion_db']:.0f} dB)".replace(".", ",")
    v = {"bueno": "el enlace debería ir bien", "justo": "el enlace va justo", "no_llega": "lo más probable es que no llegue"}[b["veredicto"]]
    return f"En {p['distancia_km']:.1f} km {vista}; con margen de {b['margen_db']:.0f} dB {v}.".replace(".", ",", 1)


# ---------- calculadoras ----------
TIPOS = ("antena", "potencia", "cable", "roe", "horizonte", "espacio_libre")


def calculadora(tipo: str, q: dict) -> dict:
    """Una calculadora por tipo. Lanza ValueError con un mensaje claro si faltan datos."""
    def n(k, defecto=None):
        v = q.get(k, defecto)
        if v is None:
            raise ValueError(f"Falta «{k}»")
        try:
            return float(str(v).replace(",", "."))
        except ValueError as e:
            raise ValueError(f"«{k}» no es un número") from e

    if tipo == "antena":
        f, vf = n("freq_mhz"), n("factor_velocidad", 0.95)
        lam = lambda_m(f)
        return {"freq_mhz": f, "lambda_m": round(lam, 3), "factor_velocidad": vf,
                "cuarto_onda_cm": round(lam / 4 * vf * 100, 1), "media_onda_cm": round(lam / 2 * vf * 100, 1),
                "cinco_octavos_cm": round(lam * 5 / 8 * vf * 100, 1), "dipolo_cada_brazo_cm": round(lam / 4 * vf * 100, 1),
                "nota": "Longitudes de partida: corta un poco más largo y ajusta con el medidor de ROE."}
    if tipo == "potencia":
        if q.get("dbm") is not None:
            dbm = n("dbm"); w = dbm_a_w(dbm)
        else:
            w = n("w"); dbm = w_a_dbm(w)
        g, perd = n("ganancia_dbi", 0), n("perdidas_db", 0)
        pire = dbm + g - perd
        return {"w": round(w, 4), "dbm": round(dbm, 1), "dbw": round(dbm - 30, 1), "ganancia_dbi": g, "perdidas_db": perd,
                "pire_dbm": round(pire, 1), "pire_w": round(dbm_a_w(pire), 2), "pra_w": round(dbm_a_w(pire - 2.15), 2),
                "nota": "PIRE: frente a antena isótropa; PRA (ERP): frente a dipolo (2,15 dB menos)."}
    if tipo == "cable":
        t, m, f = str(q.get("cable") or "rg58"), n("metros"), n("freq_mhz")
        db = cable_db(t, m, f)
        if db is None:
            raise ValueError("Cable desconocido: " + ", ".join(CABLES))
        llega = 10 ** (-db / 10)
        out = {"cable": CABLES[t.lower().replace("-", "").replace(" ", "")][0], "metros": m, "freq_mhz": f, "perdida_db": db,
               "llega_pct": round(100 * llega)}
        if q.get("w") is not None:
            out["w_entrada"] = n("w"); out["w_antena"] = round(n("w") * llega, 2)
        out["comparar"] = {CABLES[k][0]: cable_db(k, m, f) for k in CABLES}
        return out
    if tipo == "roe":
        if q.get("roe") is not None:
            s = n("roe")
            if s < 1:
                raise ValueError("La ROE es 1 o más")
            g = (s - 1) / (s + 1)
        elif q.get("w_directa") is not None and q.get("w_reflejada") is not None:
            fw, rw = n("w_directa"), n("w_reflejada")
            if fw <= 0 or rw < 0 or rw >= fw:
                raise ValueError("La reflejada tiene que ser menor que la directa")
            g = math.sqrt(rw / fw); s = (1 + g) / (1 - g)
        else:
            raise ValueError("Da «roe» o «w_directa» y «w_reflejada»")
        s = round(s, 2)
        rl = -20 * math.log10(g) if g > 0 else None
        ml = -10 * math.log10(1 - g * g) if g < 1 else None
        return {"roe": s, "coef_reflexion": round(g, 3), "reflejada_pct": round(100 * g * g, 1),
                "perdida_retorno_db": round(rl, 1) if rl else None, "perdida_desadaptacion_db": round(ml, 2) if ml is not None else None,
                "valoracion": "excelente" if s <= 1.5 else "aceptable" if s <= 2 else "mejorable" if s <= 3 else "mala"}
    if tipo == "horizonte":
        h1, h2 = n("h1_m"), n("h2_m", 1.5)
        a, b = horizonte_km(h1), horizonte_km(h2)
        return {"h1_m": h1, "h2_m": h2, "horizonte_1_km": round(a, 1), "horizonte_2_km": round(b, 1), "alcance_km": round(a + b, 1),
                "optico_km": round(math.sqrt(2 * R_KM * h1 / 1000) + math.sqrt(2 * R_KM * h2 / 1000), 1),
                "nota": "Sobre terreno llano y con refracción estándar (k = 4/3); las montañas lo cambian todo: usa el perfil de enlace."}
    if tipo == "espacio_libre":
        d, f = n("km"), n("freq_mhz")
        return {"km": d, "freq_mhz": f, "perdida_db": round(fspl_db(d, f), 1)}
    raise ValueError("Tipo desconocido: " + ", ".join(TIPOS))
