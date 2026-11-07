"""Dónde se guardan las cuentas y las herramientas.

- Con la variable DATABASE_URL (Postgres: Supabase, Neon, Render Postgres...) los datos viven en una base de datos
  EXTERNA y sobreviven a despliegues y reinicios. Es lo que hay que usar en producción.
- Sin ella se usan archivos JSON en disco (valen para desarrollo; en Render sin disco persistente se BORRAN).
  También se acepta DATABASE_URL=sqlite:///ruta/archivo.db para pruebas.
"""
import os
import json
import time
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


class FileStore:
    kind = "files"

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._rlock = threading.RLock()
        self._tl = threading.local()

    def _path(self, name):
        return self.dir / (name + ".json")

    def load(self, name, default):
        p = self._path(name)
        if not p.exists():
            self.dump(name, default)
            return json.loads(json.dumps(default))
        with open(p, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def dump(self, name, data):
        p = self._path(name)
        tmp = p.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(p)

    @contextmanager
    def lock(self):
        with self._rlock:
            depth = getattr(self._tl, "depth", 0)
            fh = None
            if depth == 0 and fcntl:
                fh = open(self.dir / ".lock", "a")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            self._tl.depth = depth + 1
            try:
                yield
            finally:
                self._tl.depth = depth
                if fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        fh.close()


class _SqlCore:
    """Conexión (una por hilo) y bloqueo; compartido por todos los almacenes de este proceso."""

    def __init__(self, url):
        self.url = url
        self.sqlite = url.startswith("sqlite:")
        self.path = url.split("sqlite:///", 1)[1] if self.sqlite else None
        self.ph = "?" if self.sqlite else "%s"
        self._tl = threading.local()
        self._rlock = threading.RLock()
        self.run("CREATE TABLE IF NOT EXISTS tb_docs (name TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at DOUBLE PRECISION)")
        self.run("CREATE TABLE IF NOT EXISTS tb_lock (id INTEGER PRIMARY KEY)")
        self.run("INSERT INTO tb_lock (id) VALUES (1) ON CONFLICT (id) DO NOTHING")

    def _connect(self):
        if self.sqlite:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            return c
        import psycopg2  # pip install psycopg2-binary
        c = psycopg2.connect(self.url, connect_timeout=10)
        c.autocommit = True
        return c

    def conn(self):
        c = getattr(self._tl, "conn", None)
        if c is None:
            c = self._connect()
            self._tl.conn = c
        return c

    def reset(self):
        c = getattr(self._tl, "conn", None)
        self._tl.conn = None
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def run(self, sql, params=(), fetch=False):
        retry = getattr(self._tl, "depth", 0) == 0  # dentro de una transacción no se puede reconectar a medias
        for attempt in (0, 1):
            try:
                cur = self.conn().cursor()
                cur.execute(sql.replace("?", self.ph), params)
                rows = cur.fetchall() if fetch else None
                cur.close()
                return rows
            except Exception as e:
                if attempt == 0 and retry and type(e).__name__ in ("OperationalError", "InterfaceError"):
                    self.reset()
                    continue
                raise

    @contextmanager
    def lock(self):
        """Transacción exclusiva (entre hilos y entre procesos): sirve también con pgbouncer en modo transacción."""
        with self._rlock:
            depth = getattr(self._tl, "depth", 0)
            c = self.conn()
            if depth == 0:
                if self.sqlite:
                    c.execute("BEGIN IMMEDIATE")
                else:
                    c.autocommit = False
                    cur = c.cursor()
                    cur.execute("SELECT id FROM tb_lock WHERE id = 1 FOR UPDATE")
                    cur.close()
            self._tl.depth = depth + 1
            ok = False
            try:
                yield
                ok = True
            finally:
                self._tl.depth = depth
                if depth == 0:
                    try:
                        if self.sqlite:
                            c.execute("COMMIT" if ok else "ROLLBACK")
                        else:
                            (c.commit if ok else c.rollback)()
                            c.autocommit = True
                    except Exception:
                        self.reset()
                        raise


class SqlStore:
    kind = "database"

    def __init__(self, core, namespace, legacy_dir=None):
        self.core, self.ns, self.legacy_dir = core, namespace, legacy_dir

    def _key(self, name):
        return self.ns + "/" + name

    def load(self, name, default):
        rows = self.core.run("SELECT data FROM tb_docs WHERE name = ?", (self._key(name),), fetch=True)
        if rows:
            return json.loads(rows[0][0])
        data = default
        legacy = Path(self.legacy_dir) / (name + ".json") if self.legacy_dir else None
        if legacy and legacy.exists():  # primera vez con base de datos: se importan los datos antiguos en archivos
            try:
                data = json.loads(legacy.read_text(encoding="utf-8"))
            except Exception:
                data = default
        self.core.run("INSERT INTO tb_docs (name, data, updated_at) VALUES (?, ?, ?) ON CONFLICT (name) DO NOTHING",
                      (self._key(name), json.dumps(data, ensure_ascii=False), time.time()))
        return json.loads(json.dumps(data))

    def dump(self, name, data):
        self.core.run("INSERT INTO tb_docs (name, data, updated_at) VALUES (?, ?, ?) "
                      "ON CONFLICT (name) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
                      (self._key(name), json.dumps(data, ensure_ascii=False), time.time()))

    def lock(self):
        return self.core.lock()


_core = None
_core_lock = threading.Lock()


def make_store(namespace, directory):
    """Almacén de documentos JSON: base de datos si hay DATABASE_URL; si no, archivos en `directory`."""
    global _core
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return FileStore(directory)
    with _core_lock:
        if _core is None:
            _core = _SqlCore(url)
    return SqlStore(_core, namespace, directory)
