import os
import re
import threading
from contextlib import contextmanager

try:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
except ImportError as _ie:
    raise ImportError(
        "psycopg2-binary is required. Add 'psycopg2-binary>=2.9.9' to requirements.txt "
        "and re-deploy."
    ) from _ie


import urllib.parse


def _sanitize_pg_url(url: str) -> str:
    if not url:
        return url
    url = url.strip().strip("'\"")
    # Handle accidental "DATABASE_URL=..." pasted into the Render value box
    for var_prefix in ("DATABASE_URL=", "DATABASE_URL =", "DATABASE_URI=", "DATABASE_URI ="):
        if url.startswith(var_prefix):
            url = url[len(var_prefix):].strip().strip("'\"")
            break

    prefix = ""
    for p in ("postgresql://", "postgres://"):
        if url.startswith(p):
            prefix = p
            break
    if not prefix:
        return url
    rest = url[len(prefix):]
    if "@" not in rest:
        return "postgresql://" + rest
    userinfo, hostinfo = rest.rsplit("@", 1)
    if ":" in userinfo:
        user, pwd = userinfo.split(":", 1)
        user = urllib.parse.quote(urllib.parse.unquote(user), safe="")
        pwd = urllib.parse.quote(urllib.parse.unquote(pwd), safe="")
        return f"postgresql://{user}:{pwd}@{hostinfo}"
    return f"postgresql://{rest}"


def _build_dsn() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return _sanitize_pg_url(url)

    host = (
        os.getenv("PGHOST")
        or os.getenv("DB_HOST")
        or os.getenv("SUPABASE_DB_HOST")
        or ""
    ).strip()

    if not host:
        raise ConnectionError(
            "PostgreSQL is not configured. Set DATABASE_URL (full connection string) "
            "or set PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE on Render."
        )

    port = (os.getenv("PGPORT") or os.getenv("DB_PORT") or "5432").strip()
    user = (os.getenv("PGUSER") or os.getenv("DB_USER") or "postgres").strip()
    password = (os.getenv("PGPASSWORD") or os.getenv("DB_PASSWORD") or "").strip()
    database = (os.getenv("PGDATABASE") or os.getenv("DB_NAME") or "postgres").strip()
    sslmode = (os.getenv("PGSSLMODE") or os.getenv("DB_SSLMODE") or "require").strip()

    enc_user = urllib.parse.quote(user, safe="")
    enc_password = urllib.parse.quote(password, safe="")
    return f"postgresql://{enc_user}:{enc_password}@{host}:{port}/{database}?sslmode={sslmode}"


def _get_supabase_pooler_dsn(dsn: str) -> str:
    """
    Converts Supabase direct hostname (db.<ref>.supabase.co), which is IPv6-only,
    to the IPv4-compatible Supabase Connection Pooler (aws-0-<region>.pooler.supabase.com:5432).
    This prevents 'Network is unreachable' errors on cloud hosts like Render that lack IPv6.
    """
    if not dsn:
        return dsn
    match = re.search(r"@db\.([a-z0-9]+)\.supabase\.co(?::\d+)?", dsn)
    if not match:
        return dsn
    ref = match.group(1)
    region = (os.getenv("SUPABASE_REGION") or "ap-south-1").strip()
    pooler_host = f"aws-0-{region}.pooler.supabase.com"
    new_dsn = re.sub(r"@db\.[a-z0-9]+\.supabase\.co(?::\d+)?", f"@{pooler_host}:5432", dsn)
    new_dsn = re.sub(r"://postgres:", f"://postgres.{ref}:", new_dsn)
    return new_dsn


_POOL_LOCK = threading.Lock()
_POOL = None
_POOL_DSN = None


def _resolve_dsns():
    dsn = _build_dsn()
    pooler_dsn = _get_supabase_pooler_dsn(dsn)
    primary_dsn = pooler_dsn if pooler_dsn != dsn else dsn
    fallback_dsn = dsn if primary_dsn == pooler_dsn else pooler_dsn
    return primary_dsn, fallback_dsn


def _get_pool():
    global _POOL, _POOL_DSN
    primary_dsn, fallback_dsn = _resolve_dsns()
    if _POOL is not None and _POOL_DSN == primary_dsn and not _POOL.closed:
        return _POOL

    with _POOL_LOCK:
        if _POOL is not None and _POOL_DSN == primary_dsn and not _POOL.closed:
            return _POOL
        if _POOL is not None and not _POOL.closed:
            try:
                _POOL.closeall()
            except Exception:
                pass

        try:
            _POOL = psycopg2.pool.ThreadedConnectionPool(
                minconn=1,
                maxconn=10,
                dsn=primary_dsn,
                connect_timeout=8,
            )
            _POOL_DSN = primary_dsn
            return _POOL
        except psycopg2.OperationalError as exc:
            if fallback_dsn and fallback_dsn != primary_dsn:
                try:
                    _POOL = psycopg2.pool.ThreadedConnectionPool(
                        minconn=1,
                        maxconn=10,
                        dsn=fallback_dsn,
                        connect_timeout=8,
                    )
                    _POOL_DSN = primary_dsn
                    return _POOL
                except Exception:
                    pass
            raise ConnectionError(
                f"Failed to connect to PostgreSQL: {exc}. "
                "Verify DATABASE_URL or PG* environment variables."
            ) from exc


def _acquire_conn():
    pool = _get_pool()
    conn = pool.getconn()
    # Reset any lingering transaction state or verify connection liveness if closed
    if getattr(conn, "closed", 0):
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    conn.autocommit = False
    return pool, conn


def _release_conn(pool, conn, broken: bool = False):
    try:
        if broken:
            pool.putconn(conn, close=True)
        else:
            pool.putconn(conn)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def getConnection():
    primary_dsn, fallback_dsn = _resolve_dsns()
    try:
        conn = psycopg2.connect(primary_dsn, connect_timeout=8)
        conn.autocommit = False
        with conn.cursor() as _cur:
            _cur.execute("SELECT 1")
        conn.rollback()
        return conn
    except psycopg2.OperationalError as exc:
        if fallback_dsn and fallback_dsn != primary_dsn:
            try:
                conn = psycopg2.connect(fallback_dsn, connect_timeout=8)
                conn.autocommit = False
                with conn.cursor() as _cur:
                    _cur.execute("SELECT 1")
                conn.rollback()
                return conn
            except Exception:
                pass
        raise ConnectionError(
            f"Failed to connect to PostgreSQL: {exc}. "
            "Verify DATABASE_URL or PG* environment variables."
        ) from exc


_INSERT_RE = re.compile(r"^\s*INSERT\s+INTO\b", re.IGNORECASE)
_RETURNING_RE = re.compile(r"\bRETURNING\b", re.IGNORECASE)


def executeQuery(query: str, params=None):
    effective_query = query
    is_insert = bool(_INSERT_RE.search(query))
    has_returning = bool(_RETURNING_RE.search(query))

    if is_insert and not has_returning:
        effective_query = query.rstrip().rstrip(";") + " RETURNING *"

    last_exc = None
    for attempt in range(2):
        pool, conn = _acquire_conn()
        broken = False
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(effective_query, params)

                if cur.description:
                    rows = [dict(r) for r in cur.fetchall()]

                    if is_insert and not has_returning:
                        conn.commit()
                        last_id = None
                        if rows:
                            first_row = rows[0]
                            for pk_candidate in (
                                "id",
                                list(first_row.keys())[0] if first_row else None,
                            ):
                                if pk_candidate and pk_candidate in first_row:
                                    last_id = first_row[pk_candidate]
                                    break
                        return {
                            "affectedRows": cur.rowcount,
                            "lastrowid": last_id,
                            "_rows": rows,
                        }

                    conn.rollback()
                    return rows

                else:
                    conn.commit()
                    return {
                        "affectedRows": cur.rowcount,
                        "lastrowid": None,
                    }
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            broken = True
            last_exc = exc
            if attempt == 0:
                continue
            raise
        except psycopg2.errors.UniqueViolation as exc:
            try:
                conn.rollback()
            except Exception:
                broken = True
            raise Exception(f"Duplicate entry: {exc}") from exc
        except Exception:
            try:
                conn.rollback()
            except Exception:
                broken = True
            raise
        finally:
            _release_conn(pool, conn, broken=broken)

    raise last_exc


@contextmanager
def get_transaction_cursor():
    pool, conn = _acquire_conn()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    broken = False
    try:
        yield cur, conn
        conn.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception:
        try:
            conn.rollback()
        except Exception:
            broken = True
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass
        _release_conn(pool, conn, broken=broken)


def is_db_configured() -> bool:
    try:
        _build_dsn()
        return True
    except ConnectionError:
        return False


is_mysql_configured = is_db_configured
