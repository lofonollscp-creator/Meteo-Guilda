"""Cuota de Open-Meteo (plan gratuito: 600 por minuto, 5.000 por hora y 10.000 por día).
Cuenta cada petición saliente a *.open-meteo.com y su PESO estimado (Open-Meteo cobra por modelo, por punto y por cada 10 variables o
2 semanas: una previsión de 13 modelos y 11 variables pesa ≈ 14 consultas). Dos frenos:
- propio: si una petición haría pasar el uso estimado del MARGEN (80 %) de cualquier ventana, no se hace (los llamadores caen a los
  datos guardados), así nunca se roza el límite;
- por 429: si la fuente responde 429, frena las siguientes hasta que pase el límite que dijo (minuto, hora o día)."""
from __future__ import annotations

import os
import time
from collections import Counter, deque
from contextvars import ContextVar
from urllib.parse import parse_qs, urlsplit

import httpx

LIMITES = {"minuto": 600, "hora": 5000, "dia": 10000}
VENTANAS = {"minuto": 60, "hora": 3600, "dia": 86400}
MIEMBROS_ENSEMBLE = {"ecmwf_ifs025": 51, "ecmwf_aifs025": 51, "icon_seamless": 40, "gfs025": 31, "gfs_seamless": 31, "gem_global": 21,
                     "ukmo_global_ensemble_20km": 18}


# Quién hace la petición: «usuario» (lo que pide una persona) o «fondo:<proceso>» (bucles de fondo: pregeneración, verificación,
# avisos, coberturas…). Los de fondo solo pueden gastar hasta FONDO (50 %) de cada ventana: el resto queda reservado a las personas,
# para que un proceso de fondo nunca vuelva a dejar a nadie sin previsión (5-dic-2026: las coberturas agotaron el día entero).
ORIGEN: ContextVar[str] = ContextVar("om_origen", default="usuario")


def _fondo() -> float:
    try:
        return min(1.0, max(0.05, float(os.environ.get("MG_OM_FONDO", "0.5"))))
    except ValueError:
        return 0.5


async def en_fondo(nombre: str, coro):
    """Ejecuta `coro` (un bucle de fondo) marcando sus peticiones a Open-Meteo como de fondo (también las de sus tareas hijas)."""
    ORIGEN.set(f"fondo:{nombre}")
    return await coro


def _margen() -> float:
    try:
        return min(1.0, max(0.1, float(os.environ.get("MG_OM_MARGEN", "0.8"))))
    except ValueError:
        return 0.8


def peso(url: str) -> float:
    """Consultas que Open-Meteo descuenta por esta petición (estimación según su documentación): puntos × modelos ×
    máx(1, variables/10) × máx(1, días/14). Una petición sin esos parámetros (geocodificación, elevación) cuenta 1."""
    q = parse_qs(urlsplit(url).query)
    uno = lambda k: (q.get(k) or [""])[0]  # noqa: E731
    puntos = max(1, len([x for x in uno("latitude").split(",") if x.strip()]))
    if "/elevation" in url:
        return max(1.0, puntos / 100)
    nombres = [x.strip() for x in uno("models").split(",") if x.strip()]
    if "ensemble-api." in url:          # conjuntos: Open-Meteo cuenta ≈ un décimo de consulta por miembro (ICON-EPS, 40 miembros = 4,0)
        modelos = max(1.0, sum(MIEMBROS_ENSEMBLE.get(m, 50) for m in nombres) / 10)
    else:
        modelos = max(1, len(nombres))
    nvars = sum(len([x for x in uno(k).split(",") if x.strip()]) for k in ("hourly", "daily", "current", "minutely_15"))
    try:
        dias = int(uno("forecast_days") or 7) + int(uno("past_days") or 0)
        if uno("start_date") and uno("end_date"):          # históricos (archive): cuentan los días pedidos
            from datetime import date
            dias = (date.fromisoformat(uno("end_date")) - date.fromisoformat(uno("start_date"))).days + 1
    except ValueError:
        dias = 7
    return round(puntos * modelos * max(1.0, nvars / 10) * max(1.0, dias / 14), 2)


class CuotaAgotada(httpx.TransportError):
    """Open-Meteo ha dicho que se alcanzó su límite: no se vuelve a llamar hasta `hasta`."""


class Cuota:
    def __init__(self) -> None:
        self.eventos: deque[tuple[float, str, float, int]] = deque()   # (instante, endpoint, peso, peticiones) de las últimas 24 h
        self.hasta = 0.0                                      # epoch hasta el que se frena
        self.motivo = ""
        self.rechazadas = 0                                   # 429 recibidos desde el arranque
        self.frenadas = 0                                     # peticiones evitadas por el freno (429 o propio)
        self.autofrenadas = 0                                 # de ellas, por el freno propio (margen)
        self.margen = _margen()
        self.fondo = _fondo()
        self.por_origen: Counter = Counter()                  # peticiones por origen desde el arranque
        self.frenadas_fondo = 0                               # peticiones de fondo evitadas por la reserva

    @staticmethod
    def endpoint(url: str) -> str:
        host = url.split("//", 1)[-1].split("/", 1)[0]
        ruta = url.split(host, 1)[-1].split("?", 1)[0]
        return (host.split(".open-meteo.com")[0] + ruta) if host.endswith("open-meteo.com") else ""

    def _purga(self, now: float) -> None:
        while self.eventos and now - self.eventos[0][0] > 86400:
            self.eventos.popleft()

    def antes(self, url: str, now: float | None = None) -> None:
        """Se llama antes de cada petición. Cuenta las de Open-Meteo y lanza CuotaAgotada si hay freno activo."""
        ep = self.endpoint(url)
        if not ep:
            return
        now = time.time() if now is None else now
        if now < self.hasta:
            self.frenadas += 1
            raise CuotaAgotada(f"Open-Meteo alcanzó su límite ({self.motivo}); se reintenta a las {time.strftime('%H:%M', time.localtime(self.hasta))}")
        self._purga(now)
        w = peso(url)
        uso = self._uso(now)
        origen = ORIGEN.get()
        if origen != "usuario":
            for k, lim in LIMITES.items():
                if uso[k] + w > lim * min(self.fondo, self.margen):
                    self.frenadas += 1
                    self.frenadas_fondo += 1
                    raise CuotaAgotada(f"Open-Meteo: el fondo ({origen}) ya usó su parte por {k} ({round(uso[k])}/{lim}); "
                                       "lo que queda se reserva para las personas")
        for k, lim in LIMITES.items():
            if uso[k] + w > lim * self.margen:
                self.frenadas += 1
                self.autofrenadas += 1
                raise CuotaAgotada(f"Open-Meteo: uso estimado por {k} cerca del límite ({round(uso[k])}/{lim}); se usan datos guardados")
        self.eventos.append((now, ep, w, 1))
        self.por_origen[origen] += 1

    def _uso(self, now: float) -> dict[str, float]:
        """Consultas estimadas (con peso) en cada ventana."""
        out = dict.fromkeys(VENTANAS, 0.0)
        for t, _, w, _n in reversed(self.eventos):
            edad = now - t
            for k, seg in VENTANAS.items():
                if edad <= seg:
                    out[k] += w
        return out

    def limite_alcanzado(self, cuerpo: str, now: float | None = None) -> float:
        """Registra un 429. Por el texto de Open-Meteo («Minutely/Hourly/Daily API request limit exceeded») decide cuánto frenar."""
        now = time.time() if now is None else now
        t = (cuerpo or "").lower()
        if "daily" in t or "diari" in t:
            espera, self.motivo = 86400 - (now % 86400) + 60, "diario"      # hasta pasada la medianoche UTC, cuando se reinicia
        elif "hourly" in t:
            espera, self.motivo = 3600 - (now % 3600) + 30, "por hora"
        else:
            espera, self.motivo = 65, "por minuto"
        self.hasta = max(self.hasta, now + espera)
        self.rechazadas += 1
        return self.hasta

    def estado(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        self._purga(now)
        n = lambda seg: sum(k for t, _, _, k in self.eventos if now - t <= seg)  # noqa: E731
        uso = {"minuto": n(60), "hora": n(3600), "dia": n(86400)}
        est = {k: round(v, 1) for k, v in self._uso(now).items()}
        por: Counter = Counter()
        for t, ep, _, k in self.eventos:
            if now - t <= 3600:
                por[ep] += k
        return {"peticiones": uso, "consultas_estimadas": est, "limites": LIMITES, "margen": self.margen,
                "porcentaje": {k: round(100 * est[k] / LIMITES[k], 1) for k in est},
                "ultima_hora_por_servicio": dict(por.most_common()), "frenado": now < self.hasta,
                "frenado_hasta": self.hasta if now < self.hasta else None, "motivo": self.motivo if now < self.hasta else None,
                "rechazadas_429": self.rechazadas, "peticiones_evitadas": self.frenadas, "evitadas_por_margen": self.autofrenadas,
                "reserva_fondo": self.fondo, "evitadas_al_fondo": self.frenadas_fondo, "por_origen": dict(self.por_origen.most_common()),
                "nota": "«peticiones» son peticiones HTTP; «consultas_estimadas» y «porcentaje» aplican el peso con el que Open-Meteo las cuenta "
                        "(modelos × puntos × variables/10 × días/14). Por encima del margen no se consulta y se usan datos guardados. "
                        "Se guarda en la base (kv_cache) cada 2 min y al parar, así que sobrevive a los reinicios."}

    # ---------- persistencia (kv_cache) ----------
    def exportar(self, now: float | None = None) -> dict:
        """Uso de las últimas 24 h agrupado por minuto y servicio (pequeño: como mucho 1440 × servicios) y el freno por 429."""
        now = time.time() if now is None else now
        self._purga(now)
        g: dict[tuple[int, str], list] = {}
        for t, ep, w, k in self.eventos:
            b = g.setdefault((int(t // 60) * 60, ep), [0.0, 0])
            b[0] += w
            b[1] += k
        return {"v": 1, "eventos": [[t, ep, round(w, 2), k] for (t, ep), (w, k) in sorted(g.items())],
                "hasta": self.hasta, "motivo": self.motivo, "rechazadas": self.rechazadas}

    def importar(self, d: dict, now: float | None = None) -> None:
        """Recupera lo guardado (se suma a lo que ya haya contado este proceso)."""
        now = time.time() if now is None else now
        if not isinstance(d, dict) or d.get("v") != 1:
            return
        previos = [(float(t), str(ep), float(w), int(k)) for t, ep, w, k in d.get("eventos", []) if now - float(t) <= 86400]
        self.eventos = deque(sorted([*previos, *self.eventos]))
        if float(d.get("hasta") or 0) > max(now, self.hasta):
            self.hasta, self.motivo = float(d["hasta"]), str(d.get("motivo") or "")
        self.rechazadas += int(d.get("rechazadas") or 0)


CLAVE_KV = "openmeteo:cuota"


def guardar() -> bool:
    """Guarda el contador en kv_cache (sin base, no pasa nada: se reintenta en la siguiente vuelta)."""
    import json
    from .db import pool
    try:
        with pool().connection(timeout=5) as con:
            con.execute("INSERT INTO kv_cache (k, v) VALUES (%s, %s) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, updated_at = now()",
                        [CLAVE_KV, json.dumps(cuota.exportar(), separators=(",", ":"))])
        return True
    except Exception:  # noqa: BLE001
        return False


def cargar() -> bool:
    import json
    from .db import pool
    try:
        with pool().connection(timeout=5) as con:
            r = con.execute("SELECT v FROM kv_cache WHERE k = %s", [CLAVE_KV]).fetchone()
        if r:
            cuota.importar(json.loads(r["v"]))
        return bool(r)
    except Exception:  # noqa: BLE001
        return False


cuota = Cuota()


async def hook_antes(request: httpx.Request) -> None:
    cuota.antes(str(request.url))


async def hook_despues(response: httpx.Response) -> None:
    if response.status_code == 429 and cuota.endpoint(str(response.request.url)):
        await response.aread()
        cuota.limite_alcanzado(response.text)
