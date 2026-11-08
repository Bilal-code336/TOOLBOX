"""Cuentas de Community Tools: email + contraseña, Google y control de cuentas por el administrador.

Los datos viven en TUS archivos (users.json / sessions.json), no en un servicio externo:
tú decides quién entra, quién está suspendido y quién se borra.
"""
import os
import re
import json
import uuid
import time
import hashlib
import hmac
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows

try:
    import bcrypt
except ImportError:
    bcrypt = None

import secrets
import unicodedata

from docstore import make_store

SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")
PUBLIC_FIELDS = ("id", "email", "name", "created_at", "tools_count", "provider", "picture", "handle", "bio", "email_verified")
HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,22}[a-z0-9]$")  # 3-24, sin guion al principio ni al final
RESERVED_HANDLES = {"admin", "administrator", "api", "u", "me", "toolbox", "community", "comunidad", "login", "register",
                    "root", "null", "undefined", "www", "support", "soporte", "staff", "moderator", "system"}
BIO_MAX = 500
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def slugify_handle(text: str) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:24].strip("-")
    return t if len(t) >= 3 else (t + "-user").strip("-")[:24]


def _unique_handle(base: str, taken: set) -> str:
    base = slugify_handle(base)
    if base in RESERVED_HANDLES:
        base = (base + "-user")[:24]
    cand, i = base, 2
    while cand in taken or cand in RESERVED_HANDLES or not HANDLE_RE.match(cand):
        suffix = "-" + str(i)
        cand = (base[: 24 - len(suffix)].strip("-") + suffix)
        i += 1
    return cand


def clean_text(s: str, limit: int) -> str:
    s = _CTRL.sub("", (s or "").replace("\r\n", "\n")).strip()
    return re.sub(r"\n{3,}", "\n\n", s)[:limit]


def _hash_sid(session_id: str) -> str:
    """En disco solo se guarda el hash de la sesión: si se filtra el archivo, no sirven para entrar."""
    return hashlib.sha256((session_id or "").encode()).hexdigest()


def public_user(user: dict) -> dict:
    d = {k: user.get(k) for k in PUBLIC_FIELDS if k in user}
    d["is_admin"] = user.get("role") == "admin"
    return d


# ---------------------------------------------------------------- almacenamiento
class AuthStorage:
    def __init__(self, data_dir: str = None):
        if data_dir is None:
            data_dir = os.environ.get("AUTH_DATA_DIR", os.path.join(os.path.dirname(__file__), "data", "auth"))
        self.store = make_store("auth", data_dir)
        self._lock = threading.RLock()
        self._defaults = {"users": {"users": [], "version": 1}, "sessions": {"sessions": [], "version": 1}}
        self.users_file, self.sessions_file = "users", "sessions"
        for name in ("users", "sessions"):
            self._load(name)  # crea el documento vacío la primera vez
        self.ensure_handles()

    @contextmanager
    def _tx(self):
        """Bloqueo de todo el ciclo leer-modificar-guardar (hilos y procesos)."""
        with self._lock:
            with self.store.lock():
                yield

    def _load(self, name) -> dict:
        return self.store.load(name, self._defaults[name])

    def _dump(self, name, data: dict):
        self.store.dump(name, data)

    # --- usuarios
    def get_user_by_email(self, email: str) -> Optional[dict]:
        email = (email or "").lower()
        with self._tx():
            for u in self._load(self.users_file)["users"]:
                if u.get("email", "").lower() == email:
                    return u
        return None

    def get_user_by_id(self, user_id: str) -> Optional[dict]:
        with self._tx():
            for u in self._load(self.users_file)["users"]:
                if u.get("id") == user_id:
                    return u
        return None

    def ensure_handles(self):
        """Las cuentas antiguas (sin página de usuario) reciben su @usuario automáticamente."""
        with self._tx():
            data = self._load(self.users_file)
            taken = {u.get("handle") for u in data["users"] if u.get("handle")}
            changed = False
            for u in data["users"]:
                if not u.get("handle"):
                    u["handle"] = _unique_handle(u.get("name") or u.get("email", "").split("@")[0], taken)
                    taken.add(u["handle"])
                    changed = True
                if "bio" not in u:
                    u["bio"] = ""
                    changed = True
            if changed:
                self._dump(self.users_file, data)

    def get_user_by_handle(self, handle: str) -> Optional[dict]:
        handle = (handle or "").lower()
        with self._tx():
            for u in self._load(self.users_file)["users"]:
                if u.get("handle") == handle:
                    return u
        return None

    def update_profile(self, user_id: str, name=None, bio=None, handle=None):
        """Devuelve (usuario, None) o (None, (mensaje, estado_http)). La unicidad del @usuario se comprueba dentro del bloqueo."""
        with self._tx():
            data = self._load(self.users_file)
            me = next((u for u in data["users"] if u.get("id") == user_id), None)
            if not me:
                return None, ("Usuario no encontrado", 404)
            if name is not None:
                name = clean_text(name, 50)
                if not name:
                    return None, ("El nombre no puede estar vacío", 400)
                me["name"] = name
            if bio is not None:
                me["bio"] = clean_text(bio, BIO_MAX)
            if handle is not None:
                h = (handle or "").strip().lower().lstrip("@")
                if not HANDLE_RE.match(h):
                    return None, ("El usuario debe tener 3-24 caracteres: letras minúsculas, números y guiones (sin guion al principio ni al final).", 400)
                if h in RESERVED_HANDLES:
                    return None, ("Ese nombre de usuario está reservado.", 400)
                if any(u.get("handle") == h and u.get("id") != user_id for u in data["users"]):
                    return None, ("Ese nombre de usuario ya está en uso.", 409)
                me["handle"] = h
            me["updated_at"] = time.time()
            self._dump(self.users_file, data)
            return dict(me), None

    def set_verify_code(self, user_id: str, code_hash: str, force: bool = False, min_interval: int = 60):
        """Guarda el código (solo su hash, caduca a los 10 min). Devuelve (estado, dato):
        ok | active (ya hay uno vigente y no se fuerza) | wait (hay que esperar) | already | missing."""
        with self._tx():
            data = self._load(self.users_file)
            u = next((x for x in data["users"] if x.get("id") == user_id), None)
            if not u:
                return "missing", 0
            if u.get("email_verified"):
                return "already", 0
            now = time.time()
            if u.get("verify_code_hash") and u.get("verify_expires", 0) > now and not force:
                return "active", int(u["verify_expires"] - now)
            wait = min_interval - (now - u.get("verify_sent_at", 0))
            if wait > 0:
                return "wait", int(wait) + 1
            u.update(verify_code_hash=code_hash, verify_expires=now + 600, verify_sent_at=now, verify_attempts=0)
            self._dump(self.users_file, data)
            return "ok", 0

    def check_verify_code(self, user_id: str, code_hash: str):
        """Comprueba un código. Devuelve (estado, dato): ok | already | none | expired | locked | wrong(intentos que quedan)."""
        with self._tx():
            data = self._load(self.users_file)
            u = next((x for x in data["users"] if x.get("id") == user_id), None)
            if not u:
                return "none", 0
            if u.get("email_verified"):
                return "already", 0
            h = u.get("verify_code_hash")
            if not h:
                return "none", 0

            def clear():
                for k in ("verify_code_hash", "verify_expires", "verify_attempts"):
                    u.pop(k, None)
            if u.get("verify_expires", 0) < time.time():
                clear(); self._dump(self.users_file, data)
                return "expired", 0
            if hmac.compare_digest(h, code_hash):
                u["email_verified"] = True
                clear(); self._dump(self.users_file, data)
                return "ok", 0
            u["verify_attempts"] = u.get("verify_attempts", 0) + 1
            left = 5 - u["verify_attempts"]
            if left <= 0:
                clear(); self._dump(self.users_file, data)
                return "locked", 0
            self._dump(self.users_file, data)
            return "wrong", left

    def get_user_by_google_sub(self, sub: str) -> Optional[dict]:
        with self._tx():
            for u in self._load(self.users_file)["users"]:
                if u.get("google_sub") and u["google_sub"] == sub:
                    return u
        return None

    def list_users(self) -> list:
        with self._tx():
            return list(self._load(self.users_file)["users"])

    def create_user(self, email: str, password_hash: str, name: str, **extra) -> Optional[str]:
        """Devuelve el id, o None si el email ya existe (comprobado dentro del bloqueo)."""
        with self._tx():
            data = self._load(self.users_file)
            if any(u.get("email", "").lower() == email.lower() for u in data["users"]):
                return None
            user = {
                "id": uuid.uuid4().hex[:12], "email": email.lower(), "name": name[:50],
                "password_hash": password_hash, "created_at": time.time(),
                "email_verified": False, "tools_count": 0,
                "status": "active", "provider": "password",
            }
            user["handle"] = _unique_handle(name, {u.get("handle") for u in data["users"] if u.get("handle")})
            user["bio"] = ""
            user.update(extra)
            data["users"].append(user)
            self._dump(self.users_file, data)
            return user["id"]

    def update_user(self, user_id: str, updates: dict) -> bool:
        with self._tx():
            data = self._load(self.users_file)
            for u in data["users"]:
                if u.get("id") == user_id:
                    u.update(updates)
                    u["updated_at"] = time.time()
                    self._dump(self.users_file, data)
                    return True
        return False

    def delete_user(self, user_id: str) -> bool:
        with self._tx():
            data = self._load(self.users_file)
            n = len(data["users"])
            data["users"] = [u for u in data["users"] if u.get("id") != user_id]
            if len(data["users"]) == n:
                return False
            self._dump(self.users_file, data)
            s = self._load(self.sessions_file)
            s["sessions"] = [x for x in s["sessions"] if x.get("user_id") != user_id]
            self._dump(self.sessions_file, s)
            return True

    def _bump_tools(self, user_id: str, delta: int):
        with self._tx():
            data = self._load(self.users_file)
            for u in data["users"]:
                if u.get("id") == user_id:
                    u["tools_count"] = max(0, u.get("tools_count", 0) + delta)
                    self._dump(self.users_file, data)
                    return

    def increment_tools_count(self, user_id: str):
        self._bump_tools(user_id, 1)

    def decrement_tools_count(self, user_id: str):
        self._bump_tools(user_id, -1)

    # --- sesiones
    def create_session(self, user_id: str, ip: str = "", user_agent: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._tx():
            data = self._load(self.sessions_file)
            data["sessions"] = [s for s in data["sessions"] if s.get("expires_at", 0) > now]  # limpia caducadas
            data["sessions"].append({
                "id": _hash_sid(token), "user_id": user_id, "created_at": now,
                "expires_at": now + SESSION_DAYS * 86400, "ip": ip, "user_agent": (user_agent or "")[:200],
            })
            self._dump(self.sessions_file, data)
        return token

    def get_session(self, token: str) -> Optional[dict]:
        h, now = _hash_sid(token), time.time()
        with self._tx():
            for s in self._load(self.sessions_file)["sessions"]:
                if s.get("id") == h and s.get("expires_at", 0) > now:
                    return s
        return None

    def delete_session(self, token: str) -> bool:
        h = _hash_sid(token)
        with self._tx():
            data = self._load(self.sessions_file)
            n = len(data["sessions"])
            data["sessions"] = [s for s in data["sessions"] if s.get("id") != h]
            if len(data["sessions"]) == n:
                return False
            self._dump(self.sessions_file, data)
            return True

    def delete_user_sessions(self, user_id: str):
        with self._tx():
            data = self._load(self.sessions_file)
            data["sessions"] = [s for s in data["sessions"] if s.get("user_id") != user_id]
            self._dump(self.sessions_file, data)

    def cleanup_expired_sessions(self):
        now = time.time()
        with self._tx():
            data = self._load(self.sessions_file)
            data["sessions"] = [s for s in data["sessions"] if s.get("expires_at", 0) > now]
            self._dump(self.sessions_file, data)


# ---------------------------------------------------------------- contraseñas
def hash_password(password: str) -> str:
    """bcrypt si está instalado; si no, scrypt (stdlib). Nunca SHA-256 a pelo."""
    if bcrypt is not None:
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$" + salt.hex() + "$" + dk.hex()


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False  # cuentas solo-Google no tienen contraseña
    try:
        if stored.startswith("$2"):
            return bcrypt is not None and bcrypt.checkpw(password.encode(), stored.encode())
        if stored.startswith("scrypt$"):
            _, salt, dk = stored.split("$")
            test = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
            return hmac.compare_digest(test.hex(), dk)
        if re.fullmatch(r"[0-9a-f]{64}", stored):  # formato antiguo (SHA-256): se acepta y se re-hashea al entrar
            return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)
    except Exception:
        return False
    return False


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def verify_csrf_token(token: str, expected: str) -> bool:
    return hmac.compare_digest(token or "", expected or "")


# ---------------------------------------------------------------- límite de intentos
class AttemptLimiter:
    """Frena fuerza bruta: por email y por IP, ventana deslizante en memoria."""

    def __init__(self, max_per_key: int = 8, max_per_ip: int = 40, window: int = 900):
        self.max_key, self.max_ip, self.window = max_per_key, max_per_ip, window
        self._hits = {}
        self._lock = threading.Lock()

    def _recent(self, k):
        now = time.time()
        q = [t for t in self._hits.get(k, []) if now - t < self.window]
        self._hits[k] = q
        return q

    def blocked(self, ip: str, key: str = "") -> bool:
        with self._lock:
            if len(self._recent(("ip", ip))) >= self.max_ip:
                return True
            return bool(key) and len(self._recent(("key", key.lower()))) >= self.max_key

    def fail(self, ip: str, key: str = ""):
        with self._lock:
            now = time.time()
            self._recent(("ip", ip)).append(now)
            if key:
                self._recent(("key", key.lower())).append(now)
            if len(self._hits) > 5000:  # no crecer sin límite
                self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < self.window}

    def reset(self, key: str):
        with self._lock:
            self._hits.pop(("key", key.lower()), None)


# ---------------------------------------------------------------- Google
def verify_google_credential(credential: str, client_id: str) -> dict:
    """Valida el ID token de Google en el servidor (firma, caducidad y audiencia)."""
    import requests
    if not client_id:
        raise ValueError("Google no está configurado")
    r = requests.get("https://oauth2.googleapis.com/tokeninfo", params={"id_token": credential}, timeout=8)
    if r.status_code != 200:
        raise ValueError("Token de Google no válido")
    info = r.json()
    if info.get("aud") != client_id:
        raise ValueError("Token de Google para otra aplicación")
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise ValueError("Emisor no válido")
    if str(info.get("email_verified")).lower() != "true" or not info.get("email") or not info.get("sub"):
        raise ValueError("Tu email de Google no está verificado")
    return info


# ---------------------------------------------------------------- gestor
class AuthManager:
    def __init__(self, storage: AuthStorage):
        self.storage = storage
        self.limiter = AttemptLimiter()

    # sesión actual (cookie o cabecera Bearer)
    def get_current_user(self, request) -> Optional[dict]:
        token = request.cookies.get("session_id")
        if not token:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                token = auth[7:]
        if not token:
            return None
        session = self.storage.get_session(token)
        if not session:
            return None
        user = self.storage.get_user_by_id(session["user_id"])
        if not user or user.get("status", "active") != "active":
            return None
        return public_user(user)

    def get_admin(self, request) -> Optional[dict]:
        """La cuenta de la sesión actual, solo si es administradora y está activa."""
        pub = self.get_current_user(request)
        if not pub:
            return None
        user = self.storage.get_user_by_id(pub["id"])
        return public_user(user) if user and user.get("role") == "admin" else None

    def require_auth(self, request) -> dict:
        user = self.get_current_user(request)
        if not user:
            from flask import abort
            abort(401, description="Authentication required")
        return user

    def _start(self, user: dict, ip: str, ua: str) -> dict:
        self.storage.update_user(user["id"], {"last_login_at": time.time()})
        sid = self.storage.create_session(user["id"], ip, ua)
        return {"user": public_user(user), "session_id": sid}

    def register(self, email: str, password: str, name: str, ip: str = "", user_agent: str = "") -> dict:
        if os.environ.get("REGISTRATION_OPEN", "1") == "0":
            return {"error": "El registro está cerrado por ahora.", "status": 403}
        email, name = (email or "").strip().lower(), (name or "").strip()
        if self.limiter.blocked(ip):
            return {"error": "Demasiados intentos. Prueba en unos minutos.", "status": 429}
        if not EMAIL_RE.match(email):
            return {"error": "Email no válido", "status": 400}
        if not (8 <= len(password or "") <= 128):
            return {"error": "La contraseña debe tener entre 8 y 128 caracteres", "status": 400}
        if not name or len(name) > 50:
            return {"error": "Nombre requerido (máx. 50 caracteres)", "status": 400}
        uid = self.storage.create_user(email, hash_password(password), name)
        self.limiter.fail(ip)  # cada registro cuenta para el límite por IP (anti-spam de cuentas)
        if not uid:
            return {"error": "Ese email ya está registrado. Inicia sesión o usa Google.", "status": 409}
        return self._start(self.storage.get_user_by_id(uid), ip, user_agent)

    def login(self, email: str, password: str, ip: str = "", user_agent: str = "") -> dict:
        email = (email or "").strip().lower()
        if self.limiter.blocked(ip, email):
            return {"error": "Demasiados intentos. Prueba en unos minutos.", "status": 429}
        user = self.storage.get_user_by_email(email)
        # se verifica siempre (aunque no exista el usuario) para no delatar emails por el tiempo de respuesta
        ok = verify_password(password or "", (user or {}).get("password_hash", "") or hash_password("x"))
        if not user or not ok:
            self.limiter.fail(ip, email)
            return {"error": "Credenciales inválidas", "status": 401}
        if user.get("status", "active") != "active":
            return {"error": "Tu cuenta está suspendida. Contacta con el administrador.", "status": 403}
        self.limiter.reset(email)
        stored = user.get("password_hash", "")
        if re.fullmatch(r"[0-9a-f]{64}", stored or ""):  # sube el hash antiguo a uno fuerte
            self.storage.update_user(user["id"], {"password_hash": hash_password(password)})
        return self._start(user, ip, user_agent)

    def login_google(self, credential: str, ip: str = "", user_agent: str = "") -> dict:
        if self.limiter.blocked(ip):
            return {"error": "Demasiados intentos. Prueba en unos minutos.", "status": 429}
        try:
            info = verify_google_credential(credential or "", os.environ.get("GOOGLE_CLIENT_ID", ""))
        except Exception as e:
            self.limiter.fail(ip)
            return {"error": str(e) if isinstance(e, ValueError) else "No se pudo verificar con Google", "status": 401}
        sub, email = info["sub"], info["email"].lower()
        name = (info.get("name") or email.split("@")[0]).strip()[:50]
        user = self.storage.get_user_by_google_sub(sub) or self.storage.get_user_by_email(email)
        if user and user.get("status", "active") != "active":
            return {"error": "Tu cuenta está suspendida. Contacta con el administrador.", "status": 403}
        if user is None:
            if os.environ.get("REGISTRATION_OPEN", "1") == "0":
                return {"error": "El registro está cerrado por ahora.", "status": 403}
            uid = self.storage.create_user(email, "", name, provider="google", google_sub=sub,
                                           email_verified=True, picture=(info.get("picture") or "")[:300])
            user = self.storage.get_user_by_id(uid) if uid else self.storage.get_user_by_email(email)
        elif not user.get("google_sub"):
            # Cuenta con ese email creada con contraseña: Google demuestra que el email es de quien entra.
            # Se quita la contraseña y se cierran sus sesiones por si alguien registró ese email antes (secuestro previo).
            self.storage.update_user(user["id"], {"google_sub": sub, "provider": "google", "email_verified": True,
                                                  "password_hash": "", "picture": (info.get("picture") or "")[:300]})
            self.storage.delete_user_sessions(user["id"])
            user = self.storage.get_user_by_id(user["id"])
        return self._start(user, ip, user_agent)

    def logout(self, session_id: str) -> bool:
        return self.storage.delete_session(session_id)

    def update_profile(self, user_id: str, name=None, bio=None, handle=None) -> dict:
        user, err = self.storage.update_profile(user_id, name, bio, handle)
        if err:
            return {"error": err[0], "status": err[1]}
        return {"user": public_user(user)}

    @staticmethod
    def _code_hash(user_id: str, code: str) -> str:
        return hashlib.sha256(f"{user_id}:{code}".encode()).hexdigest()

    def start_verification(self, user_id: str, force: bool = False) -> dict:
        """Genera un código de 6 dígitos. {'status': 'ok', 'code'} | {'status': 'active'|'wait'|'already'|'missing', 'wait': s}"""
        code = f"{secrets.randbelow(10 ** 6):06d}"
        status, extra = self.storage.set_verify_code(user_id, self._code_hash(user_id, code), force)
        return {"status": status, "code": code} if status == "ok" else {"status": status, "wait": extra}

    def check_verification(self, user_id: str, code: str) -> dict:
        code = re.sub(r"\D", "", code or "")
        if len(code) != 6:
            return {"status": "invalid"}
        status, extra = self.storage.check_verify_code(user_id, self._code_hash(user_id, code))
        return {"status": status, "left": extra}

    def admin_mark_verified(self, user_id: str) -> bool:
        ok = self.storage.update_user(user_id, {"email_verified": True})
        return ok

    # --- control del administrador
    def admin_set_role(self, user_id: str, admin: bool) -> bool:
        return self.storage.update_user(user_id, {"role": "admin" if admin else "user"})

    def admin_set_suspended(self, user_id: str, suspended: bool) -> bool:
        ok = self.storage.update_user(user_id, {"status": "suspended" if suspended else "active"})
        if ok and suspended:
            self.storage.delete_user_sessions(user_id)
        return ok
