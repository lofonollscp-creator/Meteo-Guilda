"""Acceso a PostgreSQL/PostGIS (pool síncrono; los endpoints async usan asyncio.to_thread).

El pool aguanta un corte de PostgreSQL sin tumbar el proceso: abre sin esperar a la base, comprueba cada conexión antes de prestarla
(las rotas tras un reinicio de la base se descartan y se rehacen) y reintenta en segundo plano con espera creciente. Cada sesión lleva
`application_name` (se ve en pg_stat_activity qué proceso es) y un `statement_timeout` para que una consulta atascada no bloquee el pool.
Variables: MG_DB_APP (nombre en pg_stat_activity), MG_DB_STATEMENT_TIMEOUT_MS (15000), MG_DB_POOL_MAX (8)."""
from __future__ import annotations

import logging
import os
import sys
import time
from importlib import resources

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

log = logging.getLogger("db")
_pool: ConnectionPool | None = None
_ultimo_fallo = 0.0          # epoch del último fallo de available() (para el panel de salud)


def url() -> str:
    return os.environ.get("MG_DATABASE_URL", "postgresql://mg:mg@localhost:5432/meteoguilda")


def app_name() -> str:
    """Nombre del proceso en pg_stat_activity: MG_DB_APP o, si no, según el módulo arrancado (api, aprs, mcp…)."""
    n = os.environ.get("MG_DB_APP")
    if not n:
        arg = " ".join(sys.argv[:3])
        n = next((k for k in ("ingest", "mcp_server", "uvicorn", "pytest") if k in arg), "py")
        n = {"uvicorn": "api", "mcp_server": "mcp", "ingest": "aprs"}.get(n, n)
    return ("meteoguilda-" + n)[:60]


def statement_timeout_ms() -> int:
    try:
        return max(1000, int(os.environ.get("MG_DB_STATEMENT_TIMEOUT_MS", "15000")))
    except ValueError:
        return 15000


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        p = ConnectionPool(url(), min_size=1, max_size=int(os.environ.get("MG_DB_POOL_MAX", "8")), name=app_name(),
                           kwargs={"autocommit": True, "row_factory": dict_row, "connect_timeout": 5, "application_name": app_name(),
                                   "options": f"-c statement_timeout={statement_timeout_ms()} -c idle_in_transaction_session_timeout=60000"},
                           check=ConnectionPool.check_connection,      # descarta las conexiones rotas (base reiniciada) antes de usarlas
                           timeout=10, reconnect_timeout=300,          # reintenta con espera creciente; tras 5 min cede y vuelve a crecer a demanda
                           max_idle=300, open=False)
        p.open(wait=False)                                             # no bloquea el arranque si la base aún no está
        _pool = p
    return _pool


def close() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def init_schema() -> None:
    """Esquema idempotente (CREATE … IF NOT EXISTS). Sin tope de tiempo: un índice nuevo sobre una tabla grande puede tardar."""
    sql = resources.files("meteoguilda").joinpath("sql/schema.sql").read_text()
    with pool().connection(timeout=30) as con:
        con.execute("SET statement_timeout = 0")
        try:
            con.execute(sql)
        finally:
            con.execute("RESET statement_timeout")


def init_schema_con_reintentos(max_espera: float = 60, intentos: int | None = None) -> bool:
    """init_schema() reintentando con espera creciente (para procesos que arrancan antes que la base). True si lo consigue."""
    espera, n = 2.0, 0
    while True:
        try:
            init_schema()
            return True
        except Exception as e:  # noqa: BLE001
            n += 1
            if intentos is not None and n >= intentos:
                log.warning("esquema: la base no responde tras %s intentos (%s)", n, type(e).__name__)
                return False
            if n == 1 or n % 10 == 0:          # sin llenar el registro durante un corte largo
                log.warning("esquema: la base no responde (%s); reintento en %.0f s", type(e).__name__, espera)
            time.sleep(espera)
            espera = min(espera * 2, max_espera)


def available(timeout: float = 3) -> bool:
    global _ultimo_fallo
    try:
        with pool().connection(timeout=timeout) as con:
            con.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        _ultimo_fallo = time.time()
        return False


def estado_pool() -> dict:
    """Estado del pool para el panel de salud (solo recuentos)."""
    if _pool is None:
        return {"abierto": False}
    s = _pool.get_stats()
    return {"abierto": not _pool.closed, "nombre": _pool.name, "conexiones": s.get("pool_size", 0), "libres": s.get("pool_available", 0),
            "maximo": _pool.max_size, "esperando": s.get("requests_waiting", 0), "peticiones": s.get("requests_num", 0),
            "esperas_agotadas": s.get("requests_errors", 0), "conexiones_fallidas": s.get("connections_errors", 0),
            "conexiones_rotas_descartadas": s.get("connections_lost", 0), "statement_timeout_ms": statement_timeout_ms(),
            "ultimo_fallo_hace_s": int(time.time() - _ultimo_fallo) if _ultimo_fallo else None}
