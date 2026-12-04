"""Defensa en profundidad de la API (además de la puerta `forward_auth` del Caddy interno):

- **Puerta de sesión**: toda petición a /api/* que llega por el proxy (lleva X-Forwarded-For) exige la sesión de Guilda Work, salvo las
  rutas públicas a propósito (login, OAuth, metadatos, salud y descargas por enlace firmado). Así, si el Caddy se configurase mal, la API
  no quedaría abierta. Las llamadas internas del MCP (red de Docker, sin proxy) no pasan por aquí: llevan su propia identidad
  (X-Admin-Token + X-Act-As) y el MCP ya exige su token.
- **CSRF**: una petición que modifica datos (POST, PUT, PATCH, DELETE) con la cookie de sesión y que el navegador marca como de otro sitio
  (Sec-Fetch-Site «cross-site» o «same-site»: otro subdominio de guildawork.com) o con un Origin ajeno se rechaza. La cookie ya es
  SameSite=Lax, pero Lax no protege frente a los subdominios hermanos.
- **Modo QA** (MG_QA, usuario ficticio sin login): solo vale si el login NO está configurado (sin MG_OIDC_ISSUER); en producción se ignora.
"""
from __future__ import annotations

import logging
import os
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse

from . import errores_en

log = logging.getLogger("meteoguilda.seguridad")
PUBLICAS = ("/api/auth/", "/api/oauth/", "/api/health", "/api/descargar/", "/api/parte/", "/.well-known/")   # /api/parte/{token}: partes de salida compartidos (solo GET, token de 128 bits)
INSEGUROS = {"POST", "PUT", "PATCH", "DELETE"}


def login_configurado() -> bool:
    return bool(os.environ.get("MG_OIDC_ISSUER"))


def qa_activo() -> bool:
    """Usuario ficticio de la pila de pruebas: nunca con el login configurado (evita que un MG_QA olvidado abra producción)."""
    return bool(os.environ.get("MG_QA")) and not login_configurado()


def publica(path: str) -> bool:
    return not path.startswith("/api/") or path.startswith(PUBLICAS)


def origen_ajeno(request: Request) -> bool:
    """True si el navegador indica que la petición viene de otro sitio (o de otro subdominio)."""
    sfs = request.headers.get("sec-fetch-site")
    if sfs:
        return sfs not in ("same-origin", "none")
    org = request.headers.get("origin")
    if not org or org == "null":
        return bool(org)                      # «null» (iframe aislado, data:) cuenta como ajeno; sin Origin, cliente no navegador
    propios = {request.headers.get("host", ""), urlparse(os.environ.get("MG_PUBLIC_URL", "https://radio.guildawork.com")).netloc}
    return urlparse(org).netloc not in propios


async def puerta(request: Request, call_next):
    from . import auth             # import tardío: auth importa oauth y db
    path, method = request.url.path, request.method
    tiene_sesion = bool(request.cookies.get(auth.SESSION_COOKIE))
    if method in INSEGUROS and tiene_sesion and origen_ajeno(request):
        log.warning("CSRF: rechazada %s %s desde otro origen", method, path)
        return JSONResponse({"detail": errores_en.para(request, "Petición de otro sitio rechazada")}, status_code=403)
    if (login_configurado() and not qa_activo() and not publica(path) and request.headers.get("x-forwarded-for")):
        try:
            ok = tiene_sesion and auth.session_user(request) is not None
        except Exception:  # noqa: BLE001  (sin base no se puede comprobar la sesión)
            return JSONResponse({"detail": errores_en.para(request, "Servicio no disponible")}, status_code=503)
        if not ok:
            return JSONResponse({"detail": errores_en.para(request, "Inicia sesión")}, status_code=401, headers={"cache-control": "no-store", "x-auth": "login"})
    return await call_next(request)
