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
from urllib.parse import parse_qs, urlsplit

import httpx

LIMITES = {"minuto": 600, "hora": 5000, "dia": 10000}
VENTANAS = {"minuto": 60, "hora": 3600, "dia": 86400}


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
    modelos = max(1, len([x for x in uno("models").split(",") if x.strip()]))
    nvars = sum(len([x for x in uno(k).split(",") if x.strip()]) for k in ("hourly", "daily", "current", "minutely_15"))
    try:
        dias = int(uno("forecast_days") or 7) + int(uno("past_days") or 0)
    except ValueError:
        dias = 7
    return round(puntos * modelos * max(1.0, nvars / 10) * max(1.0, dias / 14), 2)


class CuotaAgotada(httpx.TransportError):
    """Open-Meteo ha dicho que se alcanzó su límite: no se vuelve a llamar hasta `hasta`."""


class Cuota:
    def __init__(self) -> None:
        self.eventos: deque[tuple[float, str, float]] = deque()   # (instante, endpoint, peso) de las últimas 24 h
        self.hasta = 0.0                                      # epoch hasta el que se frena
        self.motivo = ""
        self.rechazadas = 0                                   # 429 recibidos desde el arranque
        self.frenadas = 0                                     # peticiones evitadas por el freno (429 o propio)
        self.autofrenadas = 0                                 # de ellas, por el freno propio (margen)
        self.margen = _margen()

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
        for k, lim in LIMITES.items():
            if uso[k] + w > lim * self.margen:
                self.frenadas += 1
                self.autofrenadas += 1
                raise CuotaAgotada(f"Open-Meteo: uso estimado por {k} cerca del límite ({round(uso[k])}/{lim}); se usan datos guardados")
        self.eventos.append((now, ep, w))

    def _uso(self, now: float) -> dict[str, float]:
        """Consultas estimadas (con peso) en cada ventana."""
        out = dict.fromkeys(VENTANAS, 0.0)
        for t, _, w in reversed(self.eventos):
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
        n = lambda seg: sum(1 for t, *_ in self.eventos if now - t <= seg)  # noqa: E731
        uso = {"minuto": n(60), "hora": n(3600), "dia": len(self.eventos)}
        est = {k: round(v, 1) for k, v in self._uso(now).items()}
        por = Counter(ep for t, ep, _ in self.eventos if now - t <= 3600)
        return {"peticiones": uso, "consultas_estimadas": est, "limites": LIMITES, "margen": self.margen,
                "porcentaje": {k: round(100 * est[k] / LIMITES[k], 1) for k in est},
                "ultima_hora_por_servicio": dict(por.most_common()), "frenado": now < self.hasta,
                "frenado_hasta": self.hasta if now < self.hasta else None, "motivo": self.motivo if now < self.hasta else None,
                "rechazadas_429": self.rechazadas, "peticiones_evitadas": self.frenadas, "evitadas_por_margen": self.autofrenadas,
                "nota": "«peticiones» son peticiones HTTP; «consultas_estimadas» y «porcentaje» aplican el peso con el que Open-Meteo las cuenta "
                        "(modelos × puntos × variables/10 × días/14). Por encima del margen no se consulta y se usan datos guardados. "
                        "Se reinicia al reiniciar el servicio."}


cuota = Cuota()


async def hook_antes(request: httpx.Request) -> None:
    cuota.antes(str(request.url))


async def hook_despues(response: httpx.Response) -> None:
    if response.status_code == 429 and cuota.endpoint(str(response.request.url)):
        await response.aread()
        cuota.limite_alcanzado(response.text)
