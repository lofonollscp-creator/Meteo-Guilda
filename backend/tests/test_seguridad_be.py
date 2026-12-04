"""Seguridad del backend: sesión obligatoria en toda la API tras el proxy, CSRF, cookies, token de administración y aislamiento
entre personas (nadie lee ni toca lo de otra cambiando ids). Sin red: Hydra y Open-Meteo se simulan."""
import json
import re
import secrets
import time

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from meteoguilda import account, auth, configuracion, db, main, oauth, seguridad

from tests.test_api import api  # noqa: F401
from tests.test_v04 import FERNET

PROXY = {"x-forwarded-for": "203.0.113.7"}          # como llega todo lo que pasa por el Caddy (IP de documentación)


def _sesion(sub: str, email: str) -> str:
    token = secrets.token_urlsafe(24)
    with db.pool().connection() as con:
        con.execute("INSERT INTO web_sessions(token_hash, sub, email, expires_at) VALUES (%s,%s,%s, now() + interval '1 day')",
                    [oauth.sha256(token), sub, email])
    return token


@pytest.fixture
def seg(api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MG_OIDC_ISSUER", "https://hydra.example.test")
    monkeypatch.setenv("MG_SECRET_KEY", FERNET)
    monkeypatch.setenv("MG_ADMIN_TOKEN", "admin-de-prueba")
    monkeypatch.delenv("MG_QA", raising=False)
    monkeypatch.delenv("MG_ALLOWED_EMAILS", raising=False)
    auth._cache.clear()
    with db.pool().connection() as con:
        con.execute("TRUNCATE web_sessions, user_settings, alertas, rutas_guardadas")
    return {"a": _sesion("sub-ana", "ana@example.test"), "b": _sesion("sub-bea", "bea@example.test")}


def _cli(token: str | None = None) -> TestClient:
    c = TestClient(main.app, base_url="https://radio.example.test")
    if token:
        c.cookies.set(auth.SESSION_COOKIE, token)
    return c


def _rutas_api():
    for r in main.app.routes:
        if isinstance(r, APIRoute) and r.path.startswith("/api/"):
            for m in r.methods - {"HEAD", "OPTIONS"}:
                yield m, re.sub(r"\{[^}]+\}", "1", r.path)


# ---------- sesión obligatoria ----------
def test_toda_la_api_exige_sesion_salvo_lo_publico(seg):
    c = _cli()
    abiertas = []
    for m, path in _rutas_api():
        r = c.request(m, path, headers=PROXY)
        if r.status_code != 401 and not seguridad.publica(path):
            abiertas.append(f"{m} {path} → {r.status_code}")
    assert not abiertas, abiertas
    publicas = sorted({p for _, p in _rutas_api() if seguridad.publica(p)})
    assert all(p.startswith(("/api/auth/", "/api/oauth/", "/api/health", "/api/descargar/", "/api/parte/")) for p in publicas), publicas
    assert c.get("/api/health", headers=PROXY).status_code == 200
    # un parte compartido se abre sin sesión (404 si el token no existe), pero crear o listar partes sí la exige
    assert c.get("/api/parte/AAAAAAAAAAAAAAAAAAAAAA", headers=PROXY).status_code == 404
    assert c.get("/api/partes", headers=PROXY).status_code == 401


def test_con_sesion_se_entra_y_una_sesion_caducada_o_falsa_no(seg):
    assert _cli(seg["a"]).get("/api/me/settings", headers=PROXY).status_code == 200
    assert _cli("inventada").get("/api/me/settings", headers=PROXY).status_code == 401
    with db.pool().connection() as con:
        con.execute("UPDATE web_sessions SET expires_at = now() - interval '1 minute'")
    auth._cache.clear()
    assert _cli(seg["a"]).get("/api/me/settings", headers=PROXY).status_code == 401


def test_el_modo_qa_no_vale_con_el_login_configurado(seg, monkeypatch):
    monkeypatch.setenv("MG_QA", "1")
    assert not seguridad.qa_activo()
    assert _cli().get("/api/me/settings").status_code == 401          # ni siquiera sin pasar por el proxy
    assert any(a.startswith("MG_QA") for a in configuracion.avisos({"MG_QA": "1", "MG_OIDC_ISSUER": "https://x"}))
    monkeypatch.delenv("MG_OIDC_ISSUER")
    assert seguridad.qa_activo()


def test_identidad_delegada_solo_con_el_token_de_administracion(seg):
    c = _cli()
    assert c.get("/api/me/settings", headers={"x-act-as": "sub-ana", "x-admin-token": "mal"}).status_code == 401
    assert c.get("/api/me/settings", headers={"x-act-as": "sub-ana"}).status_code == 401
    r = c.get("/api/me/settings", headers={"x-act-as": "sub-ana", "x-admin-token": "admin-de-prueba"})
    assert r.status_code == 200


def test_token_de_administracion(seg, monkeypatch):
    c = _cli(seg["a"])
    assert c.get("/api/admin/estado").status_code == 403
    assert c.get("/api/admin/estado", headers={"x-admin-token": "admin-de-prueba "}).status_code == 403
    assert c.get("/api/admin/estado", headers={"x-admin-token": "admin-de-prueba"}).status_code == 200
    monkeypatch.setenv("MG_ADMIN_TOKEN", "")
    assert c.get("/api/admin/estado", headers={"x-admin-token": ""}).status_code == 403     # sin token configurado, nadie entra
    src = open(main.__file__).read() + open(oauth.__file__).read() + open(account.__file__).read()
    assert "== expected" not in src and "!= expected" not in src                          # siempre hmac.compare_digest


# ---------- CSRF ----------
@pytest.mark.parametrize("cab", [{"sec-fetch-site": "cross-site"}, {"sec-fetch-site": "same-site"},
                                 {"origin": "https://compras.example.test"}, {"origin": "null"}])
def test_csrf_rechaza_cambios_desde_otro_sitio(seg, cab):
    c = _cli(seg["a"])
    r = c.post("/api/me/memoria/notas", json={"texto": "nota"}, headers={**PROXY, **cab})
    assert r.status_code == 403 and "otro sitio" in r.json()["detail"]
    assert c.delete("/api/me", headers={**PROXY, **cab}).status_code == 403
    assert c.get("/api/me/settings", headers={**PROXY, **cab}).status_code == 200            # leer no cambia nada


def test_csrf_deja_pasar_lo_del_propio_sitio_y_los_clientes_sin_cookie(seg):
    c = _cli(seg["a"])
    for cab in ({"sec-fetch-site": "same-origin"}, {"origin": "https://radio.example.test"}, {}):
        assert c.post("/api/me/memoria/notas", json={"texto": "nota"}, headers={**PROXY, **cab}).status_code != 403, cab
    # sin cookie de sesión no hay nada que falsificar (p. ej. el cuaderno con clave Bearer)
    assert _cli().post("/api/profile", headers={"sec-fetch-site": "cross-site"}).status_code != 403


# ---------- cookies ----------
def test_cookie_de_sesion_httponly_secure_samesite(seg, monkeypatch):
    async def perfil(http, code, verifier, redirect):
        return {"sub": "sub-ana", "email": "ana@example.test"}
    monkeypatch.setattr(auth, "hydra_profile", perfil)
    oauth._pending["st4te"] = {"step": "weblogin", "verifier": "v", "return_to": "/", "expires": time.time() + 60}
    c = _cli()
    c.cookies.set(auth.LOGIN_COOKIE, "st4te")
    r = c.get("/api/auth/callback?state=st4te&code=abc", follow_redirects=False)
    assert r.status_code == 302
    cookie = next(v for k, v in r.headers.multi_items() if k == "set-cookie" and v.startswith(auth.SESSION_COOKIE + "="))
    low = cookie.lower()
    assert "httponly" in low and "secure" in low and "samesite=lax" in low and "path=/" in low
    # el estado de otra persona (sin su cookie mg_login) no sirve
    oauth._pending["otro"] = {"step": "weblogin", "verifier": "v", "return_to": "/", "expires": time.time() + 60}
    assert _cli().get("/api/auth/callback?state=otro&code=abc", follow_redirects=False).status_code != 302


def test_login_no_redirige_fuera_del_sitio(seg):
    for malo in ("https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)"):
        assert auth.safe_return(malo) == "/"


# ---------- aislamiento entre personas ----------
def test_alertas_y_rutas_de_otra_persona_no_se_ven_ni_se_tocan(seg):
    with db.pool().connection() as con:
        aid = con.execute("INSERT INTO alertas (sub, tipo, nombre, params) VALUES ('sub-ana','hf','de Ana','{}') RETURNING id").fetchone()["id"]
        rid = con.execute("INSERT INTO rutas_guardadas (sub, nombre, waypoints) VALUES ('sub-ana','ruta de Ana', %s) RETURNING id",
                          [json.dumps([{"lat": 42.0, "lon": 1.0}, {"lat": 42.1, "lon": 1.1}])]).fetchone()["id"]
    bea = _cli(seg["b"])
    assert all(a["id"] != aid for a in bea.get("/api/alertas", headers=PROXY).json().get("alertas", []))
    assert bea.patch(f"/api/alertas/{aid}", json={"activa": False}, headers=PROXY).status_code == 404
    assert bea.delete(f"/api/alertas/{aid}", headers=PROXY).status_code == 404
    assert bea.get(f"/api/alertas/{aid}/comprobar", headers=PROXY).status_code == 404
    assert bea.get(f"/api/rutas/{rid}", headers=PROXY).status_code == 404
    assert bea.delete(f"/api/rutas/{rid}", headers=PROXY).status_code == 404
    assert "ruta de Ana" not in bea.get("/api/rutas", headers=PROXY).text
    with db.pool().connection() as con:
        assert con.execute("SELECT activa FROM alertas WHERE id=%s", [aid]).fetchone()["activa"] is True
        assert con.execute("SELECT count(*) AS n FROM rutas_guardadas WHERE id=%s", [rid]).fetchone()["n"] == 1
    ana = _cli(seg["a"])
    assert ana.get(f"/api/rutas/{rid}", headers=PROXY).status_code == 200


def test_claves_de_ia_y_notas_son_de_cada_persona(seg):
    ana, bea = _cli(seg["a"]), _cli(seg["b"])
    r = ana.put("/api/me/key", json={"provider": "openrouter", "key": "sk-or-prueba-1234"}, headers=PROXY)
    assert r.status_code == 200 and r.json()["keys"]["openrouter"]["last4"] == "1234" and "sk-or-prueba" not in r.text
    assert "openrouter" not in bea.get("/api/me/settings", headers=PROXY).json()["keys"]
    assert bea.delete("/api/me/key?provider=openrouter", headers=PROXY).status_code == 200
    assert ana.get("/api/me/settings", headers=PROXY).json()["keys"]["openrouter"]["set"] is True     # la de Ana sigue
    ana.put("/api/me/memoria", json={"activa": True}, headers=PROXY)
    nota = ana.post("/api/me/memoria/notas", json={"texto": "secreto de Ana"}, headers=PROXY).json()["items"][0]["id"]
    bea.put("/api/me/memoria", json={"activa": True}, headers=PROXY)
    bea.delete(f"/api/me/memoria/notas/{nota}", headers=PROXY)                     # el id de otra persona no borra nada
    assert "secreto de Ana" not in bea.get("/api/me/memoria", headers=PROXY).text
    assert "secreto de Ana" in ana.get("/api/me/memoria", headers=PROXY).text
    with db.pool().connection() as con:                                                           # cifrada en reposo
        assert "sk-or-prueba" not in json.dumps(con.execute("SELECT keys FROM user_settings WHERE sub='sub-ana'").fetchone()["keys"])


def test_cuaderno_qsl_aislado_por_clave(seg):
    ka = _cli(seg["a"]).post("/api/profile", headers=PROXY).json()["key"]
    kb = _cli(seg["b"]).post("/api/profile", headers=PROXY).json()["key"]
    qso = {"call": "EA3ZZZ", "band": "20m", "mode": "SSB", "qso_at": "2026-11-28T10:00:00Z"}
    a = _cli(seg["a"])
    r = a.post("/api/qso", json=qso, headers={**PROXY, "authorization": f"Bearer {ka}"})
    assert r.status_code in (200, 201), r.text
    qid = r.json()["id"]
    b = _cli(seg["b"])
    hb = {**PROXY, "authorization": f"Bearer {kb}"}
    assert "EA3ZZZ" not in b.get("/api/qso", headers=hb).text
    assert b.patch(f"/api/qso/{qid}", json={"notes": "x"}, headers=hb).status_code == 404
    assert b.delete(f"/api/qso/{qid}", headers=hb).status_code == 404
    assert b.get("/api/qso", headers={**PROXY, "authorization": "Bearer inventada"}).status_code == 401
