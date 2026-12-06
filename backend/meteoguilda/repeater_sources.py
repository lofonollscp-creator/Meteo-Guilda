"""Fuentes de repetidores: BrandMeister (API oficial), HearHam (listado agregado), RepeaterBook (si hay permiso:
REPEATERBOOK_TOKEN) y el listado de EA1KN de 2 m y 70 cm (data/repetidores_ea1kn.json, feb-2019, posición por localizador).

Región: península ibérica, Baleares, Andorra y Francia (prefijos EA/CT/C3/F…).
No se inventa nada: solo se normalizan y fusionan datos publicados por esas fuentes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import httpx

from .db import pool

log = logging.getLogger("repeaters")
BM_URL = "https://api.brandmeister.network/v2/device"
HH_URL = "https://hearham.com/api/repeaters/v1"
RB_URL = "https://www.repeaterbook.com/api/exportROW.php"
RB_PAISES = ("Spain", "France", "Portugal", "Andorra")
BBOX = (35.0, -10.8, 51.5, 9.8)  # sur, oeste, norte, este (incluye Córcega y Andorra)
PREFIXES = ("EA", "EB", "EC", "ED", "EE", "EF", "EG", "EH", "AM", "AN", "AO", "CT", "CS", "CQ", "CR", "CU", "C3", "F", "TK", "TM")
SKIP_GROUPS = {"IRLP", "Allstar", "EchoLink"}   # nodos de internet, no repetidores
BANDS = [("10m", 28, 29.7), ("6m", 50, 54), ("4m", 70, 70.5), ("2m", 144, 146), ("70cm", 430, 440), ("23cm", 1240, 1300)]


def band_of(f: float) -> str | None:
    return next((b for b, lo, hi in BANDS if lo <= f <= hi), None)


def in_region(call: str, lat, lon) -> bool:
    if lat is None or lon is None:
        return False
    s, w, n, e = BBOX
    return s <= lat <= n and w <= lon <= e and call.upper().startswith(PREFIXES)


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def norm_bm(d: dict, now: datetime | None = None) -> dict | None:
    """Dispositivo BrandMeister -> repetidor. Descarta hotspots, inactivos y fuera de región."""
    call = str(d.get("callsign") or "").strip().upper()
    tx, rx = _f(d.get("tx")), _f(d.get("rx"))
    lat, lon = _f(d.get("lat")), _f(d.get("lng"))
    if not call or not tx or not rx or not in_region(call, lat, lon):
        return None
    shift = round((rx - tx) * 1000)
    pep, agl = _f(d.get("pep")), _f(d.get("agl"))
    if int(d.get("id") or 0) >= 10_000_000 or (shift == 0 and (pep or 0) < 10):
        return None   # hotspots personales (ID de 8-9 cifras) o simplex de baja potencia
    try:
        seen = datetime.strptime(d["last_seen"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError, TypeError):
        seen = None
    now = now or datetime.now(timezone.utc)
    if not seen or now - seen > timedelta(days=120):
        return None
    return {"name": (d.get("city") or call).strip(), "callsign": call, "band": band_of(tx), "freq_mhz": round(tx, 5),
            "shift_khz": shift, "tone_hz": None, "mode": "DMR", "network": "BrandMeister", "color_code": d.get("colorcode"),
            "dmr_id": int(d["id"]), "power_w": pep, "height_m": agl if agl and agl > 0 else 10, "range_km": 40,
            "city": (d.get("city") or "").strip() or None, "lat": lat, "lon": lon, "last_seen": seen, "website": None,
            "source": "BrandMeister", "precision_km": None}


def _mode(m: str) -> str | None:
    u = (m or "").upper()
    if u.startswith("DMR"):
        return "DMR"
    if "D-STAR" in u or "DSTAR" in u:
        return "D-STAR"
    if "YSF" in u or "C4FM" in u:
        return "C4FM"
    if u.startswith("FM"):
        return "FM"
    return None


def norm_hh(d: dict) -> dict | None:
    """Entrada de HearHam -> repetidor (frecuencias en Hz, tonos en 'encode')."""
    call = str(d.get("callsign") or "").strip().upper()
    lat, lon = _f(d.get("latitude")), _f(d.get("longitude"))
    f = _f(d.get("frequency"))
    mode = _mode(d.get("mode", ""))
    if not call or not f or not mode or d.get("group") in SKIP_GROUPS or d.get("operational") == 0 or d.get("restriction"):
        return None
    if not in_region(call, lat, lon):
        return None
    f_mhz = f / 1e6
    enc = str(d.get("encode") or "")
    cc = int(m.group(1)) if (m := re.fullmatch(r"CC(\d+)", enc.strip(), re.I)) else None
    tone = _f(enc) if cc is None else None
    desc = d.get("description") or ""
    url = re.search(r"https?://\S+", desc)
    off = _f(d.get("offset")) or 0
    power = _f(d.get("power"))
    return {"name": (d.get("city") or call).strip(), "callsign": call, "band": band_of(f_mhz), "freq_mhz": round(f_mhz, 5),
            "shift_khz": round(off / 1000), "tone_hz": tone if tone and tone > 0 else None, "mode": mode, "network": None,
            "color_code": cc, "dmr_id": None, "power_w": power, "height_m": 10, "range_km": 40,
            "city": (d.get("city") or "").strip() or None, "lat": lat, "lon": lon, "last_seen": None,
            "website": url.group(0).rstrip(".,)") if url else None, "source": "HearHam", "precision_km": None}


def locator_latlon(loc: str) -> tuple[float, float] | None:
    """Centro de un localizador Maidenhead de 4 o 6 caracteres."""
    loc = (loc or "").strip().upper()
    if not re.fullmatch(r"[A-R]{2}\d{2}([A-X]{2})?", loc):
        return None
    lon = (ord(loc[0]) - 65) * 20 - 180 + int(loc[2]) * 2
    lat = (ord(loc[1]) - 65) * 10 - 90 + int(loc[3])
    if len(loc) == 6:
        return round(lat + (ord(loc[5]) - 65) / 24 + 1 / 48, 4), round(lon + (ord(loc[4]) - 65) / 12 + 1 / 24, 4)
    return lat + 0.5, lon + 1.0


def ea1kn() -> list[dict]:
    """Repetidores FM del listado de EA1KN (estático, 2019): posición por localizador (±3 km)."""
    from importlib import resources
    try:
        d = json.loads(resources.files("meteoguilda").joinpath("data/repetidores_ea1kn.json").read_text())
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in d.get("repetidores", []):
        ll = locator_latlon(r.get("locator", ""))
        f = _f(r.get("freq_mhz"))
        if not ll or not f or not band_of(f):
            continue
        out.append({"name": r.get("gestiona") or r["callsign"], "callsign": r["callsign"].upper(), "band": band_of(f), "freq_mhz": round(f, 5),
                    "shift_khz": r.get("shift_khz"), "tone_hz": r.get("tone_hz"), "mode": r.get("mode") or "FM", "network": None,
                    "color_code": None, "dmr_id": None, "power_w": None, "height_m": 10, "range_km": 40, "city": r.get("gestiona"),
                    "lat": ll[0], "lon": ll[1], "last_seen": None, "website": None, "source": "EA1KN", "precision_km": 3.0})
    return out


def norm_rb(d: dict) -> dict | None:
    """Fila del export «rest of world» de RepeaterBook -> repetidor (solo en servicio y abiertos)."""
    call = str(d.get("Callsign") or "").strip().upper()
    f, fin = _f(d.get("Frequency")), _f(d.get("Input Freq"))
    lat, lon = _f(d.get("Lat")), _f(d.get("Long"))
    if not call or not f or not in_region(call, lat, lon) or str(d.get("Operational Status", "On-Air")).lower() not in ("on-air", ""):
        return None
    if str(d.get("Use") or "OPEN").upper() not in ("OPEN", ""):
        return None
    yes = lambda k: str(d.get(k) or "").strip().lower() in ("yes", "1", "true")  # noqa: E731
    mode = "DMR" if yes("DMR") else "D-STAR" if yes("D-Star") else "C4FM" if yes("System Fusion") else "FM" if yes("FM Analog") or not d.get("FM Analog") else None
    if not mode or not band_of(f):
        return None
    tone = _f(str(d.get("PL") or "").replace("CSQ", ""))
    cc = _f(d.get("DMR Color Code"))
    return {"name": (d.get("Nearest City") or call).strip(), "callsign": call, "band": band_of(f), "freq_mhz": round(f, 5),
            "shift_khz": round((fin - f) * 1000) if fin else None, "tone_hz": tone if tone and tone > 0 else None, "mode": mode,
            "network": None, "color_code": int(cc) if cc is not None else None, "dmr_id": None, "power_w": None, "height_m": 10,
            "range_km": 40, "city": (d.get("Nearest City") or "").strip() or None, "lat": lat, "lon": lon, "last_seen": None,
            "website": None, "source": "RepeaterBook", "precision_km": None}


async def repeaterbook(client: httpx.AsyncClient) -> list[dict]:
    """Export de RepeaterBook para España, Francia, Portugal y Andorra. Solo con REPEATERBOOK_TOKEN (permiso aprobado por RepeaterBook)."""
    tok = os.environ.get("REPEATERBOOK_TOKEN", "").strip()
    if not tok:
        return []
    out = []
    for pais in RB_PAISES:
        try:
            r = await client.get(RB_URL, params={"country": pais}, timeout=90,
                                 headers={"X-RB-App-Token": tok, "User-Agent": "MeteoGuilda/1.0 (+https://radio.guildawork.com)"})
            r.raise_for_status()
            out += [x for d in (r.json().get("results") or []) if (x := norm_rb(d))]
        except Exception as e:  # noqa: BLE001
            log.warning("RepeaterBook %s: %s %s", pais, type(e).__name__, e)
    return out


def merge(bm: list[dict], *otras: list[dict]) -> list[dict]:
    """Une las listas por orden de preferencia: mismo indicativo y salida a ≤ 12,5 kHz = mismo repetidor (gana la primera;
    las siguientes completan subtono, web y posición precisa)."""
    out: dict[tuple, dict] = {}
    for r in bm:
        out[(r["callsign"], r["freq_mhz"])] = dict(r)
    for lista in otras:
        for r in lista:
            match = next((v for (c, f), v in out.items() if c == r["callsign"] and abs(f - r["freq_mhz"]) <= 0.0125), None)
            if match:
                match["website"] = match.get("website") or r.get("website")
                match["tone_hz"] = match.get("tone_hz") or r.get("tone_hz")
                if match.get("shift_khz") is None:
                    match["shift_khz"] = r.get("shift_khz")
                if r["source"] not in match["source"]:
                    match["source"] += "+" + r["source"]
            elif (r["callsign"], r["freq_mhz"]) not in out:
                out[(r["callsign"], r["freq_mhz"])] = dict(r)
    return list(out.values())


_COLS = ["name", "callsign", "band", "freq_mhz", "shift_khz", "tone_hz", "mode", "network", "color_code", "dmr_id",
         "power_w", "height_m", "range_km", "city", "last_seen", "website", "source", "precision_km"]


def store_all(rows: list[dict]) -> int:
    """Upsert por (callsign, frecuencia) y retirada de lo que ya no figura en las fuentes (no toca datos manuales)."""
    if not rows:
        return 0
    sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in _COLS if c not in ("callsign", "freq_mhz")) + ", geom = EXCLUDED.geom, updated_at = now()"
    q = (f"INSERT INTO repeaters ({', '.join(_COLS)}, geom) VALUES ({', '.join('%s' for _ in _COLS)}, "
         "ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) ON CONFLICT (callsign, freq_mhz) DO UPDATE SET " + sets)
    with pool().connection() as con, con.cursor() as cur:
        cur.execute("SELECT now() AS t")
        t0 = cur.fetchone()["t"]
        cur.executemany(q, [[r.get(c) for c in _COLS] + [r["lon"], r["lat"]] for r in rows])
        cur.execute("DELETE FROM repeaters WHERE source ~ '^(BrandMeister|HearHam|RepeaterBook|EA1KN)' AND updated_at < %s", [t0])
    return len(rows)


async def sync(client: httpx.AsyncClient) -> dict:
    bm_raw = (await client.get(BM_URL, timeout=120)).json()
    hh_raw = (await client.get(HH_URL, timeout=120)).json()
    now = datetime.now(timezone.utc)
    bm = [r for d in bm_raw if (r := norm_bm(d, now))]
    hh = [r for d in hh_raw if (r := norm_hh(d))]
    rb = await repeaterbook(client)
    ek = ea1kn()
    from .repetidor_propuestas import bajas
    fuera = await asyncio.to_thread(bajas)
    rows = [r for r in merge(bm, rb, hh, ek) if (r["callsign"], round(r["freq_mhz"], 4)) not in fuera]
    n = await asyncio.to_thread(store_all, rows)
    log.info("repetidores: BM %s + RB %s + HH %s + EA1KN %s -> %s", len(bm), len(rb), len(hh), len(ek), n)
    return {"brandmeister": len(bm), "repeaterbook": len(rb), "hearham": len(hh), "ea1kn": len(ek), "total": n,
            "repeaterbook_activo": bool(os.environ.get("REPEATERBOOK_TOKEN"))}


def needs_sync(max_age_days: int = 7) -> bool:
    with pool().connection() as con:
        r = con.execute("SELECT count(*) AS n, max(updated_at) AS u FROM repeaters WHERE source ~ '(BrandMeister|HearHam)'").fetchone()
    return r["n"] == 0 or r["u"] is None or datetime.now(timezone.utc) - r["u"] > timedelta(days=max_age_days)
