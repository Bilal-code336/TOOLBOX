import json
import os
import re
import time
import traceback
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
import base64
import io
import threading
import uuid

import requests
from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    request,
    send_from_directory,
    stream_with_context,
)
from werkzeug.utils import secure_filename

# static_folder=None: si no, Flask crea una ruta /./<archivo> que se salta ruta_permitida()
# y permitiría descargar el código del servidor. Los archivos se sirven por la ruta /<path:filename>.
app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max file size
app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(__file__), 'uploads')

# Crear carpeta de uploads si no existe
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

ALLOWED_EXTENSIONS = {'txt', 'pdf', 'doc', 'docx', 'png', 'jpg', 'jpeg', 'gif', 'md'}

# Community tools imports
from community.storage import CommunityStorage
from community.security_review import SecurityReview
from community.rate_limit import UploadRateLimiter

# Auth imports
from auth import AuthStorage, AuthManager, AttemptLimiter, public_user, hash_password, verify_password
from werkzeug.exceptions import HTTPException
import hmac
from flask import redirect as _redirect
from urllib.parse import quote as _quote
import html as _html
import difflib
import mailer
import toolframe

# Community tools initialization
# Default to local data dir for dev; on Render set COMMUNITY_DATA_DIR env var to persistent disk path
COMMUNITY_DATA_DIR = os.environ.get("COMMUNITY_DATA_DIR", os.path.join(os.path.dirname(__file__), "data", "community"))
community_storage = CommunityStorage(COMMUNITY_DATA_DIR)
security_review = SecurityReview()
upload_rate_limiter = UploadRateLimiter(per_hour=5, per_day=20)

# Auth initialization
AUTH_DATA_DIR = os.environ.get("AUTH_DATA_DIR", os.path.join(os.path.dirname(__file__), "data", "auth"))
auth_storage = AuthStorage(AUTH_DATA_DIR)
auth_manager = AuthManager(auth_storage)

# Secret key for sessions (set in production via env var)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-in-production")

# ============================================================
# CONFIGURACIÓN (todo por variables de entorno en Render 👇)
# ============================================================
#
#   IA con RESPALDO AUTOMÁTICO: pon la clave de uno o varios proveedores gratuitos.
#   Si uno responde "too many requests" (429) o falla, el servidor salta solo al siguiente
#   y deja descansar al que falló unos segundos. Cuantos más pongas, menos errores.
#
#   GROQ_API_KEY        → https://console.groq.com        (modelo por defecto: openai/gpt-oss-120b)
#   MISTRAL_API_KEY     → https://console.mistral.ai      (mistral-small-latest)
#   OPENROUTER_API_KEY  → https://openrouter.ai           (openai/gpt-oss-120b:free)
#   SAMBANOVA_API_KEY   → https://cloud.sambanova.ai      (Meta-Llama-3.3-70B-Instruct)
#   NVIDIA_API_KEY      → https://build.nvidia.com        (Nemotron 3 Ultra)
#   EXTRA_API_KEY + EXTRA_URL + MODELO_EXTRA → cualquier otro proveedor compatible con OpenAI
#
#   IA_ORDEN            → orden de preferencia, por defecto: groq,mistral,openrouter,sambanova,nvidia,extra
#   IA_MAX_TOKENS       → tope de respuesta en los proveedores no-NVIDIA (3000 por defecto)
#   IA_ESPERA_429       → segundos que descansa un proveedor tras un 429 (25 por defecto)
#   MODELO_GROQ, MODELO_MISTRAL, MODELO_OPENROUTER, MODELO_SAMBANOVA → para cambiar de modelo
#
#   TAVILY_API_KEY    → recomendada: activa la búsqueda en la web
#                       (plan gratuito en https://tavily.com)
#
# Opcionales:
#   MODELO_NVIDIA, NVIDIA_URL,
#   NVIDIA_MAX_TOKENS (4096 por defecto), NVIDIA_PENSAR (0 = respuesta rápida, 1 = razonar),
#   NVIDIA_TIMEOUT_LECTURA (segundos sin recibir datos, 60 por defecto),
#   BUSQUEDAS_POR_IP_HORA, BUSQUEDAS_MAX_DIA, BUSQUEDA_MAX_RONDAS
#
# IMPORTANTE (Render → Start Command). Con el timeout de 30 s que trae gunicorn por defecto,
# las respuestas largas se cortan. Usa:
#   gunicorn TOOLBOXMOTOR:app --worker-class gthread --threads 8 --timeout 180
# ============================================================

# --- NVIDIA Nemotron ---
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY")
print("[OK] NVIDIA_API_KEY encontrada:", bool(NVIDIA_API_KEY))

MODELO_NVIDIA = os.environ.get("MODELO_NVIDIA", "nvidia/nemotron-3-ultra-550b-a55b")
NVIDIA_URL = os.environ.get(
    "NVIDIA_URL", "https://integrate.api.nvidia.com/v1/chat/completions"
)
# Nemotron 3 Ultra es un modelo que "piensa" antes de contestar: con el razonamiento activado
# tarda decenas de segundos. Para un chat lo desactivamos (NVIDIA_PENSAR=1 lo vuelve a activar).
NVIDIA_PENSAR = os.environ.get("NVIDIA_PENSAR", "0").strip().lower() in ("1", "true", "si", "sí", "yes")
NVIDIA_MAX_TOKENS = int(os.environ.get("NVIDIA_MAX_TOKENS", "4096"))
NVIDIA_TIMEOUT_LECTURA = int(os.environ.get("NVIDIA_TIMEOUT_LECTURA", "60"))

# --- Búsqueda web ---
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY")
TAVILY_URL = os.environ.get("TAVILY_URL", "https://api.tavily.com/search")
BUSQUEDA_RESULTADOS = int(os.environ.get("BUSQUEDA_RESULTADOS", "5"))
BUSQUEDA_MAX_RONDAS = int(os.environ.get("BUSQUEDA_MAX_RONDAS", "2"))
BUSQUEDAS_MAX_POR_RESPUESTA = int(os.environ.get("BUSQUEDAS_MAX_POR_RESPUESTA", "3"))
# Protege tu cuota gratuita de búsquedas frente a abusos
BUSQUEDAS_POR_IP_HORA = int(os.environ.get("BUSQUEDAS_POR_IP_HORA", "20"))
BUSQUEDAS_MAX_DIA = int(os.environ.get("BUSQUEDAS_MAX_DIA", "300"))

print(
    "[INFO] Búsqueda web:",
    "Tavily" if TAVILY_API_KEY else "sin TAVILY_API_KEY (se intentará DuckDuckGo si está instalado 'ddgs')",
)

# ============================================================


class ErrorNVIDIA(Exception):
    # (el nombre se mantiene por compatibilidad: ahora vale para cualquier proveedor de IA)
    def __init__(self, status, detalle, espera=None):
        super().__init__(detalle)
        self.status = status
        self.detalle = detalle
        self.espera = espera  # segundos que pide el proveedor (cabecera Retry-After), si los da


class BusquedaError(Exception):
    pass


# ============================================================
# PROVEEDORES DE IA CON RESPALDO AUTOMÁTICO
# ============================================================

IA_MAX_TOKENS = int(os.environ.get("IA_MAX_TOKENS", "3000"))
IA_ESPERA_429 = int(os.environ.get("IA_ESPERA_429", "25"))
IA_ORDEN = [
    p.strip().lower()
    for p in os.environ.get("IA_ORDEN", "groq,mistral,openrouter,sambanova,nvidia,extra").split(",")
    if p.strip()
]


def _definir_proveedores():
    """Lista de proveedores con clave configurada, en el orden de IA_ORDEN."""
    catalogo = {
        "groq": ("GROQ_API_KEY",
                 os.environ.get("GROQ_URL", "https://api.groq.com/openai/v1/chat/completions"),
                 os.environ.get("MODELO_GROQ", "openai/gpt-oss-120b")),
        "mistral": ("MISTRAL_API_KEY",
                    os.environ.get("MISTRAL_URL", "https://api.mistral.ai/v1/chat/completions"),
                    os.environ.get("MODELO_MISTRAL", "mistral-small-latest")),
        "openrouter": ("OPENROUTER_API_KEY",
                       os.environ.get("OPENROUTER_URL", "https://openrouter.ai/api/v1/chat/completions"),
                       os.environ.get("MODELO_OPENROUTER", "openai/gpt-oss-120b:free")),
        "sambanova": ("SAMBANOVA_API_KEY",
                      os.environ.get("SAMBANOVA_URL", "https://api.sambanova.ai/v1/chat/completions"),
                      os.environ.get("MODELO_SAMBANOVA", "Meta-Llama-3.3-70B-Instruct")),
        "nvidia": ("NVIDIA_API_KEY", NVIDIA_URL, MODELO_NVIDIA),
        "extra": ("EXTRA_API_KEY",
                  os.environ.get("EXTRA_URL", ""),
                  os.environ.get("MODELO_EXTRA", "")),
    }
    lista = []
    vistos = set()
    for nombre in IA_ORDEN:
        if nombre in vistos or nombre not in catalogo:
            continue
        vistos.add(nombre)
        variable, url, modelo = catalogo[nombre]
        clave = (os.environ.get(variable) or "").strip()
        if not clave or not url or not modelo:
            continue
        lista.append({
            "nombre": nombre,
            "url": url,
            "modelo": modelo,
            "clave": clave,
            # Los campos extra (chat_template_kwargs...) son solo de NVIDIA; los demás los rechazan
            "extras": nombre == "nvidia",
            "max_tokens": NVIDIA_MAX_TOKENS if nombre == "nvidia" else IA_MAX_TOKENS,
        })
    return lista


PROVEEDORES_IA = _definir_proveedores()

# Se mantiene el nombre antiguo porque otras rutas lo comprueban: ahora significa "hay alguna IA lista".
nvidia_client_ok = bool(PROVEEDORES_IA)
if nvidia_client_ok:
    print("[OK] Proveedores de IA (en orden):", ", ".join(f"{p['nombre']}:{p['modelo']}" for p in PROVEEDORES_IA))
else:
    print("\n[ERROR] No hay ninguna clave de IA. Añade GROQ_API_KEY, MISTRAL_API_KEY, OPENROUTER_API_KEY, NVIDIA_API_KEY...\n")

_ia_lock = threading.Lock()
_ia_ultimo = None     # último proveedor que respondió: sirve para avisar al usuario cuando cambia
_ia_libre_desde = {}  # nombre del proveedor -> momento (time.time()) a partir del cual vuelve a usarse


def _marcar_ocupado(prov, segundos):
    with _ia_lock:
        _ia_libre_desde[prov["nombre"]] = time.time() + segundos


def _proveedores_en_orden():
    """Primero los que están libres (en el orden configurado); después los que descansan, el que antes se libere primero."""
    ahora = time.time()
    with _ia_lock:
        libres = [p for p in PROVEEDORES_IA if _ia_libre_desde.get(p["nombre"], 0) <= ahora]
        ocupados = sorted(
            (p for p in PROVEEDORES_IA if _ia_libre_desde.get(p["nombre"], 0) > ahora),
            key=lambda p: _ia_libre_desde[p["nombre"]],
        )
    return libres + ocupados


ETIQUETAS_IA = {
    "groq": "Groq", "mistral": "Mistral", "openrouter": "OpenRouter",
    "sambanova": "SambaNova", "nvidia": "NVIDIA", "extra": "Extra",
}


def info_proveedor(prov, cambio=False):
    """Datos que ve el navegador. NUNCA incluye la clave."""
    return {
        "nombre": prov["nombre"],
        "etiqueta": ETIQUETAS_IA.get(prov["nombre"], prov["nombre"].capitalize()),
        "modelo": prov["modelo"],
        "cambio": bool(cambio),
    }


def modelo_actual():
    """El proveedor que se usaría ahora mismo (el primero que no esté descansando)."""
    orden = _proveedores_en_orden()
    return info_proveedor(orden[0]) if orden else None


def cabeceras_ia(prov):
    cab = {
        "Authorization": f"Bearer {prov['clave']}",
        "Content-Type": "application/json",
    }
    if prov["nombre"] == "openrouter":
        cab["HTTP-Referer"] = os.environ.get("SITE_URL", "https://toolbox-zci6.onrender.com")
        cab["X-Title"] = "TOOLBOX"
    return cab


# ============================================================
# RUTAS DEL SERVIDOR
# ============================================================

@app.route("/")
def inicio():
    return send_from_directory(".", "index.html")


# ============================================================
# IDIOMAS DE LA WEB (páginas generadas con build_i18n.py)
#   /      → español (index.html)
#   /en/   → inglés  (en/index.html)
#   /fr/   → francés (fr/index.html)
#   /ar/   → árabe (ar/index.html)
# Para añadir otro idioma: crea su carpeta y añade su código aquí.
# ============================================================

IDIOMAS_WEB = ("en", "fr", "ar")


def _pagina_idioma(codigo):
    return lambda: send_from_directory(codigo, "index.html")


def _redirigir(destino):
    return lambda: redirect(destino, code=301)


for _codigo in IDIOMAS_WEB:
    app.add_url_rule(f"/{_codigo}/", f"inicio_{_codigo}", _pagina_idioma(_codigo))
    app.add_url_rule(f"/{_codigo}", f"redirigir_{_codigo}", _redirigir(f"/{_codigo}/"))

app.add_url_rule("/es", "redirigir_es", _redirigir("/"))
app.add_url_rule("/es/", "redirigir_es_barra", _redirigir("/"))


# ============================================================
# TOOLBOX AI
# ============================================================

@app.route("/TOOLBOXAI")
def toolbox_ai():
    return send_from_directory(".", "TOOLBOXAI.html")


@app.route("/TOOLBOXAI.html")
def toolbox_ai_html():
    return send_from_directory(".", "TOOLBOXAI.html")


# ============================================================
# COMMUNITY TOOLS
# ============================================================

@app.route("/login")
@app.route("/login.html")
def pagina_login():
    resp = send_from_directory(".", "login.html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/community")
def community():
    return send_from_directory(".", "community.html")


@app.route("/community.html")
def community_html():
    return send_from_directory(".", "community.html")


# ============================================================
# COMMUNITY TOOLS - IDIOMAS
# ============================================================

def _pagina_comunidad_idioma(codigo):
    return lambda: send_from_directory(codigo, "community.html")


def _redirigir_comunidad(destino):
    return lambda: redirect(destino, code=301)


for _codigo in IDIOMAS_WEB:
    app.add_url_rule(f"/{_codigo}/community", f"comunidad_{_codigo}", _pagina_comunidad_idioma(_codigo))
    app.add_url_rule(f"/{_codigo}/community.html", f"comunidad_{_codigo}_html", _pagina_comunidad_idioma(_codigo))


# ============================================================
# COMMUNITY TOOLS API
# ============================================================

@app.route("/api/community/tools")
def community_tools_list():
    """List community tools with pagination, tag filter, search."""
    try:
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(50, max(1, int(request.args.get("per_page", 12))))
        tag = request.args.get("tag")
        search = request.args.get("search")

        result = community_storage.get_tools(page=page, per_page=per_page, tag=tag, search=search)

        autores = _autores()
        safe_tools = [_resumen_herramienta(tool, autores) for tool in result["tools"]]

        return jsonify({
            "ok": True,
            "tools": safe_tools,
            "total": result["total"],
            "page": result["page"],
            "pages": result["pages"],
            "per_page": result["per_page"]
        })
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


def _autores():
    """id de usuario -> datos públicos del autor (para enlazar cada herramienta con su página)."""
    return {u["id"]: {"name": u.get("name"), "handle": u.get("handle"), "status": u.get("status", "active")}
            for u in auth_storage.list_users()}


def _resumen_herramienta(tool, autores, incluir_estado=False):
    au = autores.get(tool.get("user_id"), {})
    d = {
        "id": tool["id"], "name": tool["name"], "description": tool.get("description", ""),
        "tags": tool.get("tags", []), "author": au.get("name") or tool.get("author", "Anónimo"),
        "author_handle": au.get("handle"), "views": tool.get("views", 0), "forks": tool.get("forks", 0),
        "created_at": tool.get("created_at", 0), "updated_at": tool.get("updated_at", 0),
    }
    if incluir_estado:
        d["status"] = tool.get("status", "pending_review")
        d["has_update"] = bool(tool.get("pending_update"))
        nota = tool.get("moderation_note")
        d["moderation_note"] = nota.get("text") if isinstance(nota, dict) else None
    return d


def _estado_tras_revision(review, es_admin=False):
    """Las herramientas de cuentas administradoras se publican solas (si pasan la revisión automática).
    Las demás esperan tu aprobación; AUTO_APPROVE=1 aprueba sola las de riesgo bajo."""
    if review.get("approved") and es_admin:
        return "approved"
    if os.environ.get("AUTO_APPROVE") == "1" and review.get("approved") and review.get("risk_level") == "low":
        return "approved"
    return "pending_review"


@app.route("/api/community/tools/<tool_id>")
def community_tool_get(tool_id):
    """Datos de una herramienta. El CÓDIGO solo se entrega a su autor y al administrador (el resto la ve ejecutándose)."""
    try:
        tool = community_storage.get_tool(tool_id)
        if not tool:
            return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404
        viewer = auth_manager.get_current_user(request)
        es_dueno = bool(viewer and tool.get("user_id") and viewer["id"] == tool["user_id"])
        es_admin = bool(auth_manager.get_admin(request))
        au = _autores().get(tool.get("user_id"), {})
        if not (es_dueno or es_admin) and (tool.get("status") != "approved" or au.get("status", "active") != "active"):
            return jsonify({"ok": False, "error": "Herramienta no disponible"}), 404
        data = dict(tool)
        data.pop("user_id", None)
        pu = data.pop("pending_update", None)
        nota = data.pop("moderation_note", None)
        if not (es_dueno or es_admin):
            data.pop("code", None)
        else:
            data["has_update"] = bool(pu)
            data["moderation_note"] = nota.get("text") if isinstance(nota, dict) else None
        data.update({"author": au.get("name") or tool.get("author", "Anónimo"), "author_handle": au.get("handle"), "is_owner": es_dueno})
        resp = jsonify({"ok": True, "tool": data})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/community/tools/<tool_id>/frame")
def community_tool_frame(tool_id):
    """La herramienta ya montada con la interfaz de TOOLBOX, lista para un iframe aislado."""
    _exigir_iframe()
    tool = community_storage.get_tool(tool_id)
    if not tool:
        abort(404, description="Herramienta no encontrada")
    viewer = auth_manager.get_current_user(request)
    es_dueno = bool(viewer and tool.get("user_id") and viewer["id"] == tool["user_id"])
    es_admin = bool(auth_manager.get_admin(request))
    au = _autores().get(tool.get("user_id"), {})
    if not (es_dueno or es_admin or (tool.get("status") == "approved" and au.get("status", "active") == "active")):
        abort(404, description="Herramienta no disponible")
    return _frame_response(tool.get("code", ""), request.args.get("theme"))


@app.route("/api/community/preview", methods=["POST"])
def community_preview():
    """Vista previa del editor: valida las normas de interfaz y devuelve el documento montado."""
    if not auth_manager.get_current_user(request):
        return jsonify({"ok": False, "error": "Inicia sesión primero"}), 401
    data = request.get_json(silent=True) or {}
    code = data.get("code") or ""
    if len(code) > 50000:
        return jsonify({"ok": False, "error": "Código demasiado largo (máx 50KB)"}), 400
    bad = _errores_interfaz(code)
    if bad:
        return bad
    html, _ = toolframe.render_document(code, "light" if data.get("theme") == "light" else "dark", meta_csp=True)
    return jsonify({"ok": True, "html": html})


@app.route("/api/community/tools/<tool_id>/report", methods=["POST"])
def community_tool_report(tool_id):
    user = auth_manager.get_current_user(request)
    if not user:
        return jsonify({"ok": False, "error": "Inicia sesión para denunciar"}), 401
    tool = community_storage.get_tool(tool_id)
    if not tool or tool.get("status") != "approved":
        return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404
    if tool.get("user_id") == user["id"]:
        return jsonify({"ok": False, "error": "No puedes denunciar tu propia herramienta."}), 400
    data = request.get_json(silent=True) or {}
    reason = data.get("reason") if data.get("reason") in ("copia", "contenido", "malicioso", "otro") else "otro"
    nuevo = community_storage.add_report(tool_id, user["id"], reason, str(data.get("text") or ""))
    if nuevo:
        _notificar_admin(f"Denuncia: {tool['name']}", f"{user['name']} ha denunciado «{tool['name']}» ({reason}).")
    return jsonify({"ok": True, "already": not nuevo})


@app.route("/api/community/users/<handle>")
def community_user_profile(handle):
    """Página pública de un usuario: nombre, bio y sus herramientas (el dueño ve también las pendientes)."""
    try:
        user = auth_storage.get_user_by_handle(handle)
        viewer = auth_manager.get_current_user(request)
        es_dueno = bool(viewer and user and viewer["id"] == user["id"])
        if not user or (user.get("status", "active") != "active" and not es_dueno):
            return jsonify({"ok": False, "error": "Usuario no encontrado"}), 404
        autores = {user["id"]: {"name": user.get("name"), "handle": user.get("handle")}}
        propias = [x for x in community_storage.list_all() if x.get("user_id") == user["id"]]
        visibles = propias if es_dueno else [x for x in propias if x.get("status") == "approved"]
        resp = jsonify({
            "ok": True,
            "profile": {"handle": user["handle"], "name": user.get("name"), "bio": user.get("bio", ""),
                        "created_at": user.get("created_at", 0), "is_owner": es_dueno,
                        "tools_count": len([x for x in propias if x.get("status") == "approved"])},
            "tools": [_resumen_herramienta(x, autores, incluir_estado=es_dueno) for x in visibles],
        })
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/u/<handle>")
def usuario_pagina(handle):
    """Enlace corto y compartible a la página de un usuario."""
    return _redirect("/community.html?u=" + _quote(handle.lower(), safe=""), code=302)


@app.route("/api/user/profile", methods=["PUT"])
def user_profile_update():
    user = auth_manager.require_auth(request)
    data = request.get_json(silent=True) or {}
    result = auth_manager.update_profile(user["id"], data.get("name"), data.get("bio"), data.get("handle"))
    if "error" in result:
        return jsonify({"ok": False, "error": result["error"]}), result.get("status", 400)
    return jsonify({"ok": True, "user": result["user"]})


@app.route("/api/user/tools/<tool_id>")
def user_tool_get(tool_id):
    """Una herramienta propia completa (para editarla), esté aprobada o no."""
    user = auth_manager.require_auth(request)
    tool = community_storage.get_tool(tool_id)
    if not tool:
        return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404
    if tool.get("user_id") != user["id"]:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    data = dict(tool)
    data.pop("user_id", None)
    pu = data.pop("pending_update", None)
    data.pop("moderation_note", None)
    if pu:  # el editor parte de la actualización que ya está esperando aprobación
        data.update({k: pu[k] for k in ("name", "description", "tags", "code")})
    data["has_update"] = bool(pu)
    resp = jsonify({"ok": True, "tool": data})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/community/tags")
def community_tags():
    """Get all tags for filter chips."""
    try:
        tags = community_storage.get_tags()
        return jsonify({"ok": True, "tags": tags})
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/community/upload", methods=["POST"])
def community_upload():
    """Upload new community tool with rate limiting and AI security review."""
    try:
        # Require authentication
        user = auth_manager.get_current_user(request)
        if not user:
            return jsonify({"ok": False, "error": "Autenticación requerida"}), 401
        if _verificacion_exigida() and not user.get("email_verified") and not user.get("is_admin"):
            return jsonify({"ok": False, "code": "email_unverified",
                            "error": "Verifica tu email para publicar herramientas: escribe el código de 6 dígitos que te enviamos (botón del aviso de arriba; si no lo ves, mira en spam o pide otro)."}), 403

        if user.get("tools_count", 0) >= int(os.environ.get("MAX_TOOLS_PER_USER", "30")):
            return jsonify({"ok": False, "error": "Has alcanzado el máximo de herramientas por cuenta."}), 400

        ip = ip_cliente()

        allowed, reason = upload_rate_limiter.check_limit(ip)
        if not allowed:
            return jsonify({"ok": False, "error": reason}), 429

        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()[:100]
        description = (data.get("description") or "").strip()[:1000]
        code = data.get("code") or ""
        tags = data.get("tags") or []

        if not name:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400
        if not code.strip():
            return jsonify({"ok": False, "error": "Código requerido"}), 400
        if len(code) > 50000:
            return jsonify({"ok": False, "error": "Código demasiado largo (máx 50KB)"}), 400
        if not isinstance(tags, list):
            return jsonify({"ok": False, "error": "Tags debe ser una lista"}), 400

        tags = [str(t).strip()[:30] for t in tags if str(t).strip()][:10]

        bad = _errores_interfaz(code)
        if bad:
            return bad

        review = security_review.review_tool(code, name, description)
        if not review["approved"]:
            return jsonify({
                "ok": False,
                "error": "La herramienta no pasó la revisión de seguridad.",
                "review": review
            }), 400

        tool_id = community_storage.save_tool({
            "name": name,
            "description": description,
            "code": code,
            "tags": tags,
            "author": user["name"][:50],
            "user_id": user["id"]
        })

        estado = _estado_tras_revision(review, bool(user.get("is_admin")))
        if estado != "pending_review":
            community_storage.update_tool(tool_id, {"status": estado})
        auth_storage.increment_tools_count(user["id"])
        upload_rate_limiter.record_upload(ip)
        if estado == "pending_review":
            _notificar_admin(f"Herramienta nueva pendiente: {name}", f"{user['name']} ha subido «{name}» y espera tu aprobación.")

        return jsonify({
            "ok": True,
            "tool_id": tool_id,
            "status": estado,
            "message": "Herramienta publicada." if estado == "approved" else "Herramienta recibida. Pasó la revisión automática y queda pendiente de aprobación. ¡Gracias por contribuir!",
            "review": review
        })

    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/community/tools/<tool_id>/view", methods=["POST"])
def community_tool_view(tool_id):
    """Increment view count."""
    try:
        tool = community_storage.get_tool(tool_id)
        if not tool or tool.get("status") != "approved":
            return jsonify({"ok": False, "error": "No encontrado"}), 404
        community_storage.increment_views(tool_id)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/community/tools/<tool_id>/fork", methods=["POST"])
def community_tool_fork(tool_id):
    """Copiar herramientas está desactivado: el código es de su autor."""
    return jsonify({"ok": False, "error": "Copiar herramientas no está permitido."}), 410

# ============================================================
# AUTHENTICATION API
# ============================================================

def _verificacion_exigida():
    """Se exige email verificado para publicar solo si hay correo configurado (si no, nadie podría verificar)."""
    return mailer.configured() and os.environ.get("REQUIRE_EMAIL_VERIFICATION", "1") != "0"


def _site_url():
    base = os.environ.get("SITE_URL", "").strip().rstrip("/")
    if base:
        return base
    proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() or request.scheme
    return f"{proto}://{request.host}"


def _notificar_admin(asunto, texto):
    """Aviso por correo al administrador (si defines ADMIN_NOTIFY_EMAIL y hay correo configurado)."""
    to = os.environ.get("ADMIN_NOTIFY_EMAIL", "").strip()
    if to and mailer.configured():
        try:
            mailer.send_async(to, asunto, texto + f"\n\nRevisar: {_site_url()}/admin.html\n")
        except Exception:
            print(traceback.format_exc())


def _log(admin, accion, destino="", nota=""):
    try:
        community_storage.add_log({"admin": admin.get("name"), "admin_id": admin.get("id"),
                                   "action": accion, "target": str(destino)[:120], "note": (nota or "")[:300]})
    except Exception:
        print(traceback.format_exc())


def _errores_interfaz(code):
    """Las herramientas no pueden traer su propio CSS ni salirse del kit de TOOLBOX."""
    errs = toolframe.validate_tool_html(code)
    if errs:
        return jsonify({"ok": False, "error": "El código no respeta la interfaz de TOOLBOX. Corrige estos puntos:",
                        "review": {"findings": errs}}), 400
    return None


def _exigir_iframe():
    """El documento de una herramienta solo se sirve para incrustarlo (no para abrirlo suelto ni 'ver código fuente')."""
    if request.headers.get("Sec-Fetch-Dest", "iframe") != "iframe":
        abort(403, description="Esta herramienta solo se puede ver dentro de TOOLBOX")


def _frame_response(code, theme):
    html, nonce = toolframe.render_document(code or "", "light" if theme == "light" else "dark")
    resp = app.response_class(html, mimetype="text/html")
    resp.headers["Content-Security-Policy"] = toolframe.csp(nonce)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _necesita_verificar(user):
    return bool(_verificacion_exigida() and not user.get("email_verified") and not user.get("is_admin"))


def _enviar_verificacion(user, force=False):
    """Genera un código de 6 dígitos y lo manda por correo. Devuelve el estado de start_verification."""
    res = auth_manager.start_verification(user["id"], force=force)
    if res["status"] == "ok":
        code = res["code"]
        nombre = user.get("name") or "hola"
        texto = (f"Hola {nombre},\n\nTu código de verificación de TOOLBOX es: {code}\n\n"
                 "Caduca en 10 minutos. Si no has sido tú, ignora este mensaje.\n")
        html = ('<div style="font-family:system-ui,Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;color:#121614">'
                f'<h2 style="margin:0 0 12px">Tu código de verificación</h2><p>Hola {_html.escape(nombre)}, escribe este código en TOOLBOX para verificar tu email:</p>'
                f'<p style="margin:24px 0;font-size:36px;font-weight:700;letter-spacing:.3em;font-family:ui-monospace,Consolas,monospace">{code}</p>'
                '<p style="font-size:13px;color:#5a635e">Caduca en 10 minutos. Si no has sido tú, ignora este mensaje.</p></div>')
        mailer.send_async(user["email"], f"{code} es tu código de verificación de TOOLBOX", texto, html)
    return res


def _cookie_secure():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


def _respuesta_sesion(result):
    """Convierte el resultado de login/registro/Google en respuesta JSON + cookie de sesión."""
    if "error" in result:
        return jsonify({"ok": False, "error": result["error"]}), result.get("status", 400)
    response = jsonify({"ok": True, "user": result["user"], "needs_verification": _necesita_verificar(result["user"])})
    response.set_cookie("session_id", result["session_id"], httponly=True, secure=_cookie_secure(),
                        samesite="Lax", max_age=30 * 24 * 3600, path="/")
    return response


@app.before_request
def _comprobar_origen_api():
    """Las acciones que cambian datos solo se aceptan desde esta misma web (defensa extra contra CSRF)."""
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.path.startswith(
            ("/api/auth/", "/api/user/", "/api/community/", "/api/admin/")):
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            return jsonify({"ok": False, "error": "Origen no permitido"}), 403


@app.errorhandler(HTTPException)
def _errores_api_json(e):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": e.description or e.name}), e.code
    return e


@app.route("/api/auth/config")
def auth_config():
    """Lo que necesita la página para pintar el login (el client id de Google es público)."""
    return jsonify({
        "ok": True,
        "google_client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
        "registration_open": os.environ.get("REGISTRATION_OPEN", "1") != "0",
        "verification_required": _verificacion_exigida(),
    })


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    try:
        data = request.get_json(silent=True) or {}
        result = auth_manager.register(data.get("email"), data.get("password") or "", data.get("name"),
                                       ip_cliente(), request.headers.get("User-Agent", ""))
        if "error" not in result and _verificacion_exigida():
            try:
                _enviar_verificacion(result["user"])
            except Exception:
                print(traceback.format_exc())
        return _respuesta_sesion(result)
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "Error interno"}), 500


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    try:
        data = request.get_json(silent=True) or {}
        result = auth_manager.login(data.get("email"), data.get("password") or "",
                                    ip_cliente(), request.headers.get("User-Agent", ""))
        if "error" not in result and _necesita_verificar(result["user"]):
            try:
                _enviar_verificacion(result["user"])
            except Exception:
                print(traceback.format_exc())
        return _respuesta_sesion(result)
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "Error interno"}), 500


@app.route("/api/auth/google", methods=["POST"])
def auth_google():
    try:
        data = request.get_json(silent=True) or {}
        result = auth_manager.login_google(data.get("credential"), ip_cliente(), request.headers.get("User-Agent", ""))
        return _respuesta_sesion(result)
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "Error interno"}), 500


verify_limiter = AttemptLimiter(max_per_key=5, max_per_ip=20, window=3600)


@app.route("/api/auth/resend-verification", methods=["POST"])
def auth_resend_verification():
    """Manda un código nuevo al correo de la cuenta con sesión iniciada (máx. uno por minuto y 5 por hora)."""
    user = auth_manager.get_current_user(request)
    if not user:
        return jsonify({"ok": False, "error": "Inicia sesión primero"}), 401
    if not mailer.configured():
        return jsonify({"ok": False, "error": "El envío de correos no está configurado todavía."}), 503
    if user.get("email_verified"):
        return jsonify({"ok": True, "already": True})
    ip = ip_cliente()
    if verify_limiter.blocked(ip, user["id"]):
        return jsonify({"ok": False, "error": "Demasiados envíos. Prueba más tarde."}), 429
    res = _enviar_verificacion(user, force=True)
    if res["status"] == "wait":
        return jsonify({"ok": False, "wait": res["wait"], "error": f"Espera {res['wait']} segundos antes de pedir otro código."}), 429
    if res["status"] == "already":
        return jsonify({"ok": True, "already": True})
    verify_limiter.fail(ip, user["id"])
    return jsonify({"ok": True, "wait": 60})


@app.route("/api/auth/verify-code", methods=["POST"])
def auth_verify_code():
    """Comprueba el código de 6 dígitos (5 intentos por código; caduca a los 10 minutos)."""
    user = auth_manager.get_current_user(request)
    if not user:
        return jsonify({"ok": False, "error": "Inicia sesión primero"}), 401
    res = auth_manager.check_verification(user["id"], str((request.get_json(silent=True) or {}).get("code", "")))
    st = res["status"]
    if st in ("ok", "already"):
        return jsonify({"ok": True})
    if st == "invalid":
        return jsonify({"ok": False, "error": "Escribe los 6 dígitos del código."}), 400
    if st == "wrong":
        n = res["left"]
        return jsonify({"ok": False, "error": f"Código incorrecto. Te {'queda 1 intento' if n == 1 else f'quedan {n} intentos'}."}), 400
    if st == "expired":
        return jsonify({"ok": False, "error": "El código ha caducado. Pide uno nuevo."}), 400
    if st == "locked":
        return jsonify({"ok": False, "error": "Demasiados intentos fallidos. Pide un código nuevo."}), 429
    return jsonify({"ok": False, "error": "No hay ningún código activo. Pide uno nuevo."}), 400


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    try:
        session_id = request.cookies.get("session_id")
        if session_id:
            auth_manager.logout(session_id)
        response = jsonify({"ok": True})
        response.delete_cookie("session_id", path="/")
        return response
    except Exception as e:
        return jsonify({"ok": False, "error": "Error interno"}), 500


@app.route("/api/auth/me")
def auth_me():
    try:
        user = auth_manager.get_current_user(request)
        resp = jsonify({"ok": True, "user": user})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:
        return jsonify({"ok": False, "error": "Error interno"}), 500


# ============================================================
# ADMINISTRACIÓN (solo tu cuenta): cuentas y herramientas
# Tu cuenta pasa a ser administradora UNA vez, en /admin.html, con la clave ADMIN_KEY (mín. 16 caracteres)
# puesta en las variables de entorno de Render. Después entras con tu sesión normal y la clave ya no hace falta.
# ============================================================

admin_limiter = AttemptLimiter(max_per_key=5, max_per_ip=10, window=900)


def admin_required():
    """Devuelve la cuenta administradora de la sesión actual; si no hay sesión, 401; si no es admin, 403."""
    if not auth_manager.get_current_user(request):
        abort(401, description="Inicia sesión para entrar en el panel")
    admin = auth_manager.get_admin(request)
    if not admin:
        abort(403, description="Esta cuenta no es administradora")
    return admin


@app.route("/api/admin/claim", methods=["POST"])
def admin_claim():
    """Convierte en administradora la cuenta con sesión iniciada, si se aporta la clave ADMIN_KEY correcta."""
    user = auth_manager.get_current_user(request)
    if not user:
        abort(401, description="Inicia sesión primero")
    key = os.environ.get("ADMIN_KEY", "")
    if len(key) < 16:
        abort(404, description="El panel no está activado: falta ADMIN_KEY en el servidor (mínimo 16 caracteres)")
    ip = ip_cliente()
    if admin_limiter.blocked(ip, user["id"]):
        abort(429, description="Demasiados intentos. Espera unos minutos.")
    sent = str((request.get_json(silent=True) or {}).get("key", ""))
    if not hmac.compare_digest(sent.encode(), key.encode()):
        admin_limiter.fail(ip, user["id"])
        abort(403, description="Clave incorrecta")
    auth_manager.admin_set_role(user["id"], True)
    return jsonify({"ok": True})


@app.route("/api/admin/users")
def admin_users():
    admin_required()
    users = sorted(auth_storage.list_users(), key=lambda u: u.get("created_at", 0), reverse=True)
    out = []
    for u in users:
        d = public_user(u)
        d.update({"status": u.get("status", "active"), "last_login_at": u.get("last_login_at"),
                  "email_verified": bool(u.get("email_verified"))})
        out.append(d)
    return jsonify({"ok": True, "users": out})


def _email_de(user_id):
    return (auth_storage.get_user_by_id(user_id) or {}).get("email", user_id)


@app.route("/api/admin/users/<user_id>/suspend", methods=["POST"])
def admin_user_suspend(user_id):
    admin = admin_required()
    if user_id == admin["id"]:
        abort(400, description="No puedes suspender tu propia cuenta")
    suspended = bool((request.get_json(silent=True) or {}).get("suspended", True))
    email = _email_de(user_id)
    if not auth_manager.admin_set_suspended(user_id, suspended):
        abort(404, description="Usuario no encontrado")
    _log(admin, "cuenta suspendida" if suspended else "cuenta reactivada", email)
    return jsonify({"ok": True})


@app.route("/api/admin/users/<user_id>/verify", methods=["POST"])
def admin_user_verify(user_id):
    admin = admin_required()
    email = _email_de(user_id)
    if not auth_manager.admin_mark_verified(user_id):
        abort(404, description="Usuario no encontrado")
    _log(admin, "email marcado como verificado", email)
    return jsonify({"ok": True})


@app.route("/api/admin/users/<user_id>/role", methods=["POST"])
def admin_user_role(user_id):
    admin = admin_required()
    if user_id == admin["id"]:
        abort(400, description="No puedes quitarte el rol a ti mismo")
    make_admin = bool((request.get_json(silent=True) or {}).get("admin", False))
    email = _email_de(user_id)
    if not auth_manager.admin_set_role(user_id, make_admin):
        abort(404, description="Usuario no encontrado")
    _log(admin, "rol de administrador concedido" if make_admin else "rol de administrador retirado", email)
    return jsonify({"ok": True})


@app.route("/api/admin/users/<user_id>/logout", methods=["POST"])
def admin_user_logout(user_id):
    """Cierra todas las sesiones de una cuenta."""
    admin = admin_required()
    if not auth_storage.get_user_by_id(user_id):
        abort(404, description="Usuario no encontrado")
    auth_storage.delete_user_sessions(user_id)
    _log(admin, "sesiones cerradas", _email_de(user_id))
    return jsonify({"ok": True})


@app.route("/api/admin/users/<user_id>", methods=["DELETE"])
def admin_user_delete(user_id):
    admin = admin_required()
    if user_id == admin["id"]:
        abort(400, description="No puedes eliminar tu propia cuenta desde aquí")
    email = _email_de(user_id)
    if not auth_storage.get_user_by_id(user_id):
        abort(404, description="Usuario no encontrado")
    for tool in community_storage.list_all():
        if tool.get("user_id") == user_id:
            community_storage.delete_tool(tool["id"])
            community_storage.clear_reports(tool["id"])
    auth_storage.delete_user(user_id)
    _log(admin, "cuenta eliminada (con sus herramientas)", email)
    return jsonify({"ok": True})


@app.route("/api/admin/status")
def admin_status():
    admin_required()
    return jsonify({"ok": True, "storage": auth_storage.store.kind, "render": bool(os.environ.get("RENDER")),
                    "mail": mailer.configured(), "verification_required": _verificacion_exigida()})


def _vista_admin(tool, autores):
    au = autores.get(tool.get("user_id"), {})
    d = dict(tool)
    d.pop("user_id", None)
    d["author"] = au.get("name") or tool.get("author", "Anónimo")
    d["author_handle"] = au.get("handle")
    pu = d.pop("pending_update", None)
    nota = d.pop("moderation_note", None)
    d["moderation_note"] = nota.get("text") if isinstance(nota, dict) else None
    if pu:
        etiquetas = (("name", "nombre"), ("description", "descripción"), ("tags", "etiquetas"), ("code", "código"))
        diff = "".join(list(difflib.unified_diff((tool.get("code") or "").splitlines(True), (pu.get("code") or "").splitlines(True),
                                                 "versión publicada", "versión nueva", n=2))[:400])[:20000]
        d["update"] = {"submitted_at": pu.get("submitted_at"), "changed": [n for k, n in etiquetas if pu.get(k) != tool.get(k)],
                       "name": pu.get("name"), "description": pu.get("description"), "tags": pu.get("tags"), "code_diff": diff}
    return d


@app.route("/api/admin/tools")
def admin_tools():
    admin_required()
    flt = request.args.get("status") or ""
    q = (request.args.get("q") or "").strip().lower()
    tools = community_storage.list_all()
    if flt == "review":
        tools = [x for x in tools if x.get("status") == "pending_review" or x.get("pending_update")]
    elif flt == "update":
        tools = [x for x in tools if x.get("pending_update")]
    elif flt:
        tools = [x for x in tools if x.get("status") == flt]
    autores = _autores()
    if q:
        tools = [x for x in tools if q in x.get("name", "").lower() or q in x.get("description", "").lower()
                 or q in (autores.get(x.get("user_id"), {}).get("name") or x.get("author", "")).lower()]
    return jsonify({"ok": True, "tools": [_vista_admin(x, autores) for x in tools[:200]]})


@app.route("/api/admin/tools/<tool_id>/status", methods=["POST"])
def admin_tool_status(tool_id):
    """Aprobar, rechazar o retirar una herramienta (con motivo opcional que verá su autor)."""
    admin = admin_required()
    body = request.get_json(silent=True) or {}
    status, note = body.get("status"), str(body.get("note") or "")[:300]
    if status not in ("approved", "rejected", "pending_review"):
        abort(400, description="Estado no válido")
    tool = community_storage.get_tool(tool_id)
    if not tool:
        abort(404, description="Herramienta no encontrada")
    upd = {"status": status, "moderation_note": {"text": note, "at": time.time(), "kind": "removed"} if (note and status != "approved") else None}
    if status != "approved":
        upd["pending_update"] = None
    community_storage.update_tool(tool_id, upd)
    if status == "rejected":
        community_storage.clear_reports(tool_id)
    _log(admin, {"approved": "herramienta aprobada", "rejected": "herramienta rechazada/retirada", "pending_review": "herramienta devuelta a revisión"}[status], tool["name"], note)
    return jsonify({"ok": True})


@app.route("/api/admin/tools/<tool_id>/update", methods=["POST"])
def admin_tool_update(tool_id):
    """Aprobar o rechazar la actualización pendiente de una herramienta ya publicada."""
    admin = admin_required()
    body = request.get_json(silent=True) or {}
    action, note = body.get("action"), str(body.get("note") or "")[:300]
    tool = community_storage.get_tool(tool_id)
    if not tool:
        abort(404, description="Herramienta no encontrada")
    pu = tool.get("pending_update")
    if not pu:
        abort(404, description="No hay ninguna actualización pendiente")
    if action == "approve":
        community_storage.update_tool(tool_id, {"name": pu["name"], "description": pu["description"], "tags": pu["tags"], "code": pu["code"],
                                                "updated_at": time.time(), "pending_update": None, "moderation_note": None})
        _log(admin, "actualización aprobada", tool["name"])
    elif action == "reject":
        community_storage.update_tool(tool_id, {"pending_update": None,
                                                "moderation_note": {"text": note or "Sin motivo indicado.", "at": time.time(), "kind": "update_rejected"}})
        _log(admin, "actualización rechazada", tool["name"], note)
    else:
        abort(400, description="Acción no válida")
    return jsonify({"ok": True})


@app.route("/api/admin/tools/<tool_id>/frame")
def admin_tool_frame(tool_id):
    """Vista previa para el admin de la versión publicada (live) o de la actualización pendiente (update)."""
    admin_required()
    _exigir_iframe()
    tool = community_storage.get_tool(tool_id)
    if not tool:
        abort(404, description="Herramienta no encontrada")
    src = tool.get("pending_update") if request.args.get("which") == "update" and tool.get("pending_update") else tool
    return _frame_response(src.get("code", ""), request.args.get("theme"))


@app.route("/api/admin/tools/<tool_id>", methods=["DELETE"])
def admin_tool_delete(tool_id):
    admin = admin_required()
    tool = community_storage.get_tool(tool_id)
    if not tool or not community_storage.delete_tool(tool_id):
        abort(404, description="Herramienta no encontrada")
    if tool.get("user_id"):
        auth_storage.decrement_tools_count(tool["user_id"])
    community_storage.clear_reports(tool_id)
    _log(admin, "herramienta eliminada", tool["name"])
    return jsonify({"ok": True})


@app.route("/api/admin/stats")
def admin_stats():
    admin_required()
    users, tools = auth_storage.list_users(), community_storage.list_all()
    return jsonify({"ok": True,
                    "users": {"total": len(users), "suspended": sum(1 for u in users if u.get("status") == "suspended"),
                              "unverified": sum(1 for u in users if not u.get("email_verified"))},
                    "tools": {"approved": sum(1 for x in tools if x.get("status") == "approved"),
                              "pending": sum(1 for x in tools if x.get("status") == "pending_review"),
                              "rejected": sum(1 for x in tools if x.get("status") == "rejected"),
                              "updates": sum(1 for x in tools if x.get("pending_update"))},
                    "reports": len({r["tool_id"] for r in community_storage.list_reports()})})


@app.route("/api/admin/reports")
def admin_reports():
    admin_required()
    autores, users = _autores(), {u["id"]: u for u in auth_storage.list_users()}
    grupos = {}
    for r in community_storage.list_reports():
        tool = community_storage.get_tool(r["tool_id"])
        if not tool:
            continue
        g = grupos.setdefault(r["tool_id"], {"tool_id": r["tool_id"], "tool_name": tool["name"], "status": tool.get("status"),
                                             "author": autores.get(tool.get("user_id"), {}).get("name") or tool.get("author"),
                                             "author_handle": autores.get(tool.get("user_id"), {}).get("handle"), "reports": []})
        g["reports"].append({"reason": r["reason"], "text": r["text"], "at": r["at"], "reporter": (users.get(r["reporter_id"]) or {}).get("name", "—")})
    return jsonify({"ok": True, "groups": list(grupos.values())})


@app.route("/api/admin/reports/<tool_id>/dismiss", methods=["POST"])
def admin_report_dismiss(tool_id):
    admin = admin_required()
    n = community_storage.clear_reports(tool_id)
    _log(admin, "denuncias descartadas", (community_storage.get_tool(tool_id) or {}).get("name", tool_id))
    return jsonify({"ok": True, "removed": n})


@app.route("/api/admin/log")
def admin_log_list():
    admin_required()
    return jsonify({"ok": True, "entries": community_storage.get_log(150)})



# ============================================================
# USER DASHBOARD API
# ============================================================

@app.route("/api/user/tools")
def user_tools():
    """Get authenticated user's tools."""
    try:
        user = auth_manager.require_auth(request)
        page = max(1, int(request.args.get("page", 1)))
        per_page = min(50, max(1, int(request.args.get("per_page", 12))))

        result = community_storage.get_tools_by_user(user["id"], page=page, per_page=per_page)

        safe_tools = []
        for tool in result["tools"]:
            safe_tools.append({
                "id": tool["id"],
                "name": tool["name"],
                "description": tool["description"],
                "tags": tool["tags"],
                "views": tool.get("views", 0),
                "forks": tool.get("forks", 0),
                "status": tool.get("status", "pending_review"),
                "created_at": tool.get("created_at", 0),
                "updated_at": tool.get("updated_at", 0)
            })

        return jsonify({
            "ok": True,
            "tools": safe_tools,
            "total": result["total"],
            "page": result["page"],
            "pages": result["pages"],
            "per_page": result["per_page"]
        })
    except HTTPException:
        raise
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/user/tools/<tool_id>", methods=["DELETE"])
def user_delete_tool(tool_id):
    """Delete user's own tool."""
    try:
        user = auth_manager.require_auth(request)

        tool = community_storage.get_tool(tool_id)
        if not tool:
            return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404

        if tool.get("user_id") != user["id"]:
            return jsonify({"ok": False, "error": "No autorizado"}), 403

        community_storage.delete_tool(tool_id)
        auth_storage.decrement_tools_count(user["id"])

        return jsonify({"ok": True, "message": "Herramienta eliminada"})
    except HTTPException:
        raise
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/user/tools/<tool_id>", methods=["PUT"])
def user_update_tool(tool_id):
    """Editar una herramienta propia. Si ya está publicada, la versión pública NO cambia hasta que el administrador apruebe la actualización."""
    try:
        user = auth_manager.require_auth(request)
        if _verificacion_exigida() and not user.get("email_verified") and not user.get("is_admin"):
            return jsonify({"ok": False, "code": "email_unverified",
                            "error": "Verifica tu email para publicar herramientas: escribe el código de 6 dígitos que te enviamos (botón del aviso de arriba; si no lo ves, mira en spam o pide otro)."}), 403

        tool = community_storage.get_tool(tool_id)
        if not tool:
            return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404
        if tool.get("user_id") != user["id"]:
            return jsonify({"ok": False, "error": "No autorizado"}), 403

        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()[:100]
        description = (data.get("description") or "").strip()[:1000]
        code = data.get("code") or ""
        tags = data.get("tags") or []
        if not name:
            return jsonify({"ok": False, "error": "Nombre requerido"}), 400
        if not code.strip():
            return jsonify({"ok": False, "error": "Código requerido"}), 400
        if len(code) > 50000:
            return jsonify({"ok": False, "error": "Código demasiado largo (máx 50KB)"}), 400
        if not isinstance(tags, list):
            return jsonify({"ok": False, "error": "Tags debe ser una lista"}), 400
        tags = [str(x).strip()[:30] for x in tags if str(x).strip()][:10]

        bad = _errores_interfaz(code)
        if bad:
            return bad
        review = security_review.review_tool(code, name, description)
        if not review["approved"]:
            return jsonify({"ok": False, "error": "La herramienta no pasó la revisión de seguridad.", "review": review}), 400

        es_admin = bool(user.get("is_admin"))
        estado = _estado_tras_revision(review, es_admin)
        nuevo = {"name": name, "description": description, "code": code, "tags": tags}
        if tool.get("status") == "approved" and estado != "approved":
            # ya publicada y sin aprobación automática: la actualización espera, la versión pública sigue igual
            community_storage.update_tool(tool_id, {"pending_update": dict(nuevo, submitted_at=time.time()), "moderation_note": None})
            _notificar_admin(f"ACTUALIZACIÓN pendiente: {tool['name']}", f"{user['name']} ha enviado una actualización de «{tool['name']}».")
            return jsonify({"ok": True, "status": "update_pending",
                            "message": "Actualización enviada. Hasta que la apruebe el administrador sigue visible la versión anterior."})
        community_storage.update_tool(tool_id, dict(nuevo, status=estado, updated_at=time.time(), pending_update=None, moderation_note=None))
        if estado != "approved":
            _notificar_admin(f"Herramienta pendiente: {name}", f"{user['name']} ha editado «{name}» y espera tu aprobación.")
        return jsonify({"ok": True, "status": estado,
                        "message": "Herramienta actualizada." if estado == "approved" else "Herramienta actualizada. Queda pendiente de aprobación."})
    except HTTPException:
        raise
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": "Error interno"}), 500


@app.route("/api/user/tools/<tool_id>/update", methods=["DELETE"])
def user_cancel_update(tool_id):
    """El autor retira su actualización pendiente."""
    user = auth_manager.require_auth(request)
    tool = community_storage.get_tool(tool_id)
    if not tool or tool.get("user_id") != user["id"]:
        return jsonify({"ok": False, "error": "Herramienta no encontrada"}), 404
    community_storage.update_tool(tool_id, {"pending_update": None})
    return jsonify({"ok": True})

# ============================================================
# ROBOTS
# ============================================================

@app.route("/robots.txt")
def robots():
    texto_robots = (
        "User-agent: *\n"
        "Disallow:\n\n"
        "Sitemap: https://toolbox-zci6.onrender.com/sitemap.xml"
    )
    return texto_robots, 200, {
        "Content-Type": "text/plain; charset=utf-8"
    }


# ============================================================
# ARCHIVOS HTML, CSS, JS, IMÁGENES, ETC.
# ============================================================
# Se sirven archivos de la carpeta, pero NUNCA el código del servidor,
# archivos ocultos (.git, .env…) ni ficheros de configuración.

EXTENSIONES_BLOQUEADAS = {
    ".py", ".pyc", ".env", ".md", ".toml", ".cfg", ".ini", ".lock",
    ".sh", ".yml", ".yaml", ".sql", ".db", ".sqlite", ".log", ".orig",
}
NOMBRES_BLOQUEADOS = {
    "requirements.txt", "procfile", "render.yaml", "dockerfile",
    "runtime.txt", "package.json", "package-lock.json",
}


def ruta_permitida(filename):
    partes = [p for p in filename.replace("\\", "/").split("/") if p]
    if not partes:
        return False
    if any(p.startswith(".") or p == ".." for p in partes):
        return False
    if partes[0].lower() in ("i18n", "uploads"):  # i18n: herramientas internas; uploads: archivos de usuarios
        return False
    nombre = partes[-1].lower()
    if nombre in NOMBRES_BLOQUEADOS:
        return False
    return os.path.splitext(nombre)[1] not in EXTENSIONES_BLOQUEADAS


@app.route("/<path:filename>")
def archivos(filename):
    if not ruta_permitida(filename):
        abort(404)
    return send_from_directory(".", filename)


# ============================================================
# API HOLA
# ============================================================

@app.route("/api/hola")
def hola():
    return jsonify({
        "ok": True,
        "mensaje": "TOOLBOX conectado 🚀"
    })


# ============================================================
# API STATUS
# ============================================================

@app.route("/api/status")
def status():
    return jsonify({
        "ok": True,
        "nvidia": nvidia_client_ok,
        "ia": nvidia_client_ok,
        "proveedores_ia": [p["nombre"] for p in PROVEEDORES_IA],
        "modelo_actual": modelo_actual(),
        "busqueda_web": proveedor_busqueda(),
        "servidor": "online"
    })


# ============================================================
# UTILIDADES
# ============================================================

DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def hora_madrid():
    """Hora actual en España peninsular (con horario de verano)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Madrid"))
    except Exception:
        return datetime.now(timezone.utc) + timedelta(hours=1)


def ip_cliente():
    return request.headers.get("X-Forwarded-For", request.remote_addr).split(",")[0].strip()


def limpiar_texto(texto):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", texto or "")


ROLES_ASISTENTE = {"assistant", "toolbox", "ai", "bot", "model", "system"}


def construir_conversacion(messages):
    lineas = []
    for m in (messages or [])[-12:]:
        rol = m.get("role", m.get("sender", "user"))
        texto = m.get("content", m.get("text", ""))
        if not isinstance(texto, str):
            texto = str(texto)
        texto = texto.strip()
        if not texto:
            continue
        if rol in ROLES_ASISTENTE:
            lineas.append(f"TOOLBOX AI: {texto}")
        else:
            lineas.append(f"USUARIO: {texto}")
    return "\n".join(lineas)


def linea_idioma(codigo):
    if not codigo:
        return ""
    return {
        "es": "\nResponde en español.",
        "en": "\nRespond in English.",
        "fr": "\nRépondez en français.",
        "ar": "\nأجب بالعربية.",
    }.get(codigo, "")


def proveedor_busqueda():
    if TAVILY_API_KEY:
        return "tavily"
    try:
        import ddgs  # noqa: F401
        return "duckduckgo"
    except Exception:
        return None


# ============================================================
# BÚSQUEDA WEB
# ============================================================

_busquedas_ip = defaultdict(deque)
_busquedas_dia = {"fecha": "", "total": 0}


def permitir_busqueda(ip):
    ahora = time.time()
    hoy = time.strftime("%Y-%m-%d", time.gmtime())

    if _busquedas_dia["fecha"] != hoy:
        _busquedas_dia["fecha"] = hoy
        _busquedas_dia["total"] = 0

    if _busquedas_dia["total"] >= BUSQUEDAS_MAX_DIA:
        return False, "Se ha alcanzado el límite diario de búsquedas en la web."

    cola = _busquedas_ip[ip]
    while cola and ahora - cola[0] > 3600:
        cola.popleft()
    if len(cola) >= BUSQUEDAS_POR_IP_HORA:
        return False, "Has alcanzado el límite de búsquedas por hora. Inténtalo más tarde."

    cola.append(ahora)
    _busquedas_dia["total"] += 1
    return True, ""


def _rango_tavily(recency):
    """Convierte los días que pide el modelo a un time_range válido de Tavily (nunca lanza error)."""
    try:
        dias = int(str(recency).strip())
    except (TypeError, ValueError):
        return None
    if dias <= 0:
        return None
    if dias <= 1:
        return "day"
    if dias <= 7:
        return "week"
    if dias <= 31:
        return "month"
    return "year"


def _buscar_tavily(consulta, recency=None):
    cuerpo = {
        "query": consulta,
        "max_results": BUSQUEDA_RESULTADOS,
        "search_depth": "basic",
        "include_answer": False,
    }
    rango = _rango_tavily(recency)
    if rango:
        cuerpo["time_range"] = rango

    r = requests.post(
        TAVILY_URL,
        headers={"Authorization": f"Bearer {TAVILY_API_KEY}", "Content-Type": "application/json"},
        json=cuerpo,
        timeout=15,
    )
    if r.status_code >= 400:
        raise BusquedaError(f"Tavily {r.status_code}: {r.text[:200]}")
    datos = r.json()
    return [
        {
            "id": i + 1,
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "domain": urlparse(item.get("url", "")).netloc.replace("www.", ""),
            "snippet": item.get("content", "")[:300],
        }
        for i, item in enumerate(datos.get("results", []))
    ]


def _buscar_duckduckgo(consulta):
    try:
        from ddgs import DDGS
    except Exception:
        raise BusquedaError("DuckDuckGo no disponible (instala 'ddgs').")

    with DDGS() as ddgs:
        resultados = list(ddgs.text(consulta, max_results=BUSQUEDA_RESULTADOS))

    return [
        {
            "id": i + 1,
            "title": item.get("title", ""),
            "url": item.get("href", ""),
            "domain": urlparse(item.get("href", "")).netloc.replace("www.", ""),
            "snippet": item.get("body", "")[:300],
        }
        for i, item in enumerate(resultados)
    ]


def buscar_en_web(consulta, recency=None):
    if TAVILY_API_KEY:
        return _buscar_tavily(consulta, recency)
    try:
        return _buscar_duckduckgo(consulta)
    except Exception as e:
        raise BusquedaError(str(e))


# ============================================================
# LLAMADAS A NVIDIA
# ============================================================

HERRAMIENTA_WEB = {
    "type": "function",
    "function": {
        "name": "buscar_en_web",
        "description": "Busca información actualizada en la web. Úsala cuando necesites datos recientes, noticias, precios, documentación actual, etc.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Consulta de búsqueda (máx 200 caracteres)"},
                "recency": {"type": "string", "description": "Recencia en días: '1', '7', '30', '365'"}
            },
            "required": ["query"]
        }
    }
}


def cuerpo_ia(prov, mensajes, tools=None, stream=False, extras=True):
    cuerpo = {
        "model": prov["modelo"],
        "messages": mensajes,
        "stream": stream,
        "max_tokens": prov["max_tokens"],  # sin esto algunos servidores aplican un tope bajo y cortan las respuestas
    }
    if extras and prov["extras"]:
        cuerpo["chat_template_kwargs"] = {"enable_thinking": NVIDIA_PENSAR}
        if not NVIDIA_PENSAR:
            cuerpo["force_nonempty_content"] = True
    if tools:
        cuerpo["tools"] = tools
        cuerpo["tool_choice"] = "auto"
    return cuerpo


def _enviar_proveedor(prov, mensajes, tools, stream, timeout):
    """POST a un proveedor. Si rechaza los campos extra (400/422), reintenta una vez sin ellos."""
    for extras in (True, False):
        if not extras and not prov["extras"]:
            break  # este proveedor no lleva campos extra: no hay nada que quitar
        try:
            r = requests.post(
                prov["url"],
                headers=cabeceras_ia(prov),
                json=cuerpo_ia(prov, mensajes, tools, stream, extras),
                timeout=timeout,
                stream=stream,
            )
        except requests.Timeout:
            raise ErrorNVIDIA(504, f"{prov['nombre']} ha tardado demasiado en responder. Inténtalo de nuevo.")
        except requests.RequestException as e:
            raise ErrorNVIDIA(502, f"No se pudo conectar con {prov['nombre']}: {e}")
        if extras and prov["extras"] and r.status_code in (400, 422):
            r.close()
            continue
        return r


def _abrir_respuesta(mensajes, tools, stream, timeout):
    """
    Prueba los proveedores en orden hasta que uno responda bien. Devuelve (respuesta, proveedor).
    Un 429 (demasiadas peticiones) o un fallo del servidor deja descansar a ese proveedor un rato,
    así las siguientes peticiones ni lo intentan y van directas a uno libre.
    """
    global _ia_ultimo
    ultimo = None
    for vuelta in range(2):
        for prov in _proveedores_en_orden():
            try:
                r = _enviar_proveedor(prov, mensajes, tools, stream, timeout)
                _lanzar_si_error(r)
                with _ia_lock:
                    cambio = _ia_ultimo is not None and _ia_ultimo != prov["nombre"]
                    _ia_ultimo = prov["nombre"]
                return r, dict(prov, cambio=cambio)
            except ErrorNVIDIA as e:
                ultimo = e
                if e.status == 429:
                    _marcar_ocupado(prov, min(e.espera or IA_ESPERA_429, 900))
                elif e.status in (401, 402, 403, 404):
                    _marcar_ocupado(prov, 600)  # clave, saldo o modelo mal: no insistir cada petición
                elif e.status >= 500:
                    _marcar_ocupado(prov, 15)
                print(f"[IA] {prov['nombre']} falló ({e.status}): {(e.detalle or '')[:150]}")
        # Si todos están saturados, una segunda vuelta tras una pausa corta suele bastar
        if vuelta == 0 and ultimo is not None and ultimo.status == 429:
            time.sleep(2)
            continue
        break
    raise ultimo or ErrorNVIDIA(500, "No hay ningún proveedor de IA configurado.")


def _lanzar_si_error(r):
    if r.status_code < 400:
        return
    detalle = ""
    try:
        datos = r.json()
        err = datos.get("error") if isinstance(datos, dict) else None
        if isinstance(err, dict):
            detalle = err.get("message", "")
        elif isinstance(err, str):
            detalle = err
        elif isinstance(datos, dict):
            detalle = str(datos.get("detail", ""))
    except ValueError:
        detalle = r.text[:200]
    espera = None
    try:
        espera = float(r.headers.get("retry-after", ""))
    except (TypeError, ValueError):
        pass
    r.close()
    raise ErrorNVIDIA(r.status_code, detalle or f"Error {r.status_code}", espera)


def llamar_nvidia(mensajes, tools=None, timeout=120):
    """Llama a la IA (con respaldo entre proveedores), sin streaming; para herramientas cortas."""
    r, _prov = _abrir_respuesta(mensajes, tools, False, timeout)
    try:
        return r.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ErrorNVIDIA(502, "La IA devolvió una respuesta no válida.")


def llamar_nvidia_stream(mensajes, tools=None):
    """
    Llama a la IA en modo streaming (con respaldo entre proveedores). Va generando:
      ("proveedor", datos) · ("delta", texto) · ("ping", None) · y al final ("final", {content, tool_calls?, finish_reason})
    Así el navegador recibe datos desde el primer token y la conexión no se queda muda.
    """
    r, _prov = _abrir_respuesta(mensajes, tools, True, (10, NVIDIA_TIMEOUT_LECTURA))
    yield ("proveedor", _prov)

    contenido = []
    llamadas = {}
    finish = None
    ultimo_ping = 0.0
    try:
        for linea in r.iter_lines(chunk_size=None):
            if not linea:
                continue
            if isinstance(linea, bytes):
                linea = linea.decode("utf-8", "replace")
            if not linea.startswith("data:"):
                continue
            carga = linea[5:].strip()
            if carga == "[DONE]":
                break
            try:
                trozo = json.loads(carga)
            except ValueError:
                continue
            opciones = trozo.get("choices") or []
            if not opciones:
                continue
            ch = opciones[0]
            delta = ch.get("delta") or {}

            texto = delta.get("content")
            if texto:
                contenido.append(texto)
                yield ("delta", texto)
            else:
                ahora = time.time()
                if ahora - ultimo_ping > 10:  # el modelo está razonando: mantenemos viva la conexión
                    ultimo_ping = ahora
                    yield ("ping", None)

            for tc in delta.get("tool_calls") or []:
                i = tc.get("index", 0)
                dest = llamadas.setdefault(
                    i, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                )
                if tc.get("id"):
                    dest["id"] = tc["id"]
                f = tc.get("function") or {}
                if f.get("name"):
                    dest["function"]["name"] = f["name"]
                if f.get("arguments"):
                    dest["function"]["arguments"] += f["arguments"]

            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    except requests.Timeout:
        raise ErrorNVIDIA(504, "La IA ha tardado demasiado en responder. Inténtalo de nuevo.")
    except requests.RequestException as e:
        raise ErrorNVIDIA(502, f"Se interrumpió la conexión con la IA: {e}")
    finally:
        r.close()

    msg = {"content": "".join(contenido), "finish_reason": finish}
    if llamadas:
        lista = [llamadas[i] for i in sorted(llamadas)]
        for n, ll in enumerate(lista):
            ll["id"] = ll["id"] or f"call_{n}"
        msg["tool_calls"] = lista
    yield ("final", msg)


def ronda_modelo(conversacion, tools):
    """Una vuelta al modelo reenviando al navegador lo que va escribiendo. Devuelve el mensaje final."""
    msg = None
    for tipo, valor in llamar_nvidia_stream(conversacion, tools):
        if tipo == "delta":
            yield {"type": "delta", "text": valor}
        elif tipo == "ping":
            yield {"type": "ping"}
        elif tipo == "proveedor":
            yield dict(info_proveedor(valor, valor.get("cambio")), type="provider")
        else:
            msg = valor
    return msg or {"content": ""}


def mensaje_error_amigable(e):
    if isinstance(e, ErrorNVIDIA):
        if e.status == 429:
            return "La IA está recibiendo muchas peticiones. Inténtalo de nuevo en unos segundos."
        if e.status in (401, 403):
            return "El servicio de IA no ha aceptado la clave configurada."
        return e.detalle or "Error en el servicio de IA."
    return str(e)


def preparar_mensajes(messages, ultimo_texto=""):
    """Convierte el historial del cliente en mensajes limpios {role, content}."""
    limpios = []
    for m in (messages or [])[-30:]:
        if not isinstance(m, dict):
            continue
        rol = m.get("role", m.get("sender", "user"))
        contenido = m.get("content", m.get("text", ""))
        if not isinstance(contenido, str):
            contenido = str(contenido)
        contenido = contenido.strip()
        if not contenido:
            continue
        limpios.append({
            "role": "assistant" if rol in ROLES_ASISTENTE else "user",
            "content": contenido[:12000],
        })
    if not limpios:
        limpios.append({"role": "user", "content": (str(ultimo_texto).strip() or "Hola")[:12000]})
    return limpios


def limpiar_respuesta(texto):
    texto = re.sub(r"【[^】]*】", "", texto or "")  # marcas internas de algunos modelos
    return texto.strip()


# ============================================================
# CHAT CON BÚSQUEDA WEB AUTOMÁTICA
# ============================================================

def fuente_publica(f):
    return {
        "id": f["id"],
        "title": f["title"],
        "url": f["url"],
        "domain": f["domain"],
        "snippet": f["snippet"][:240],
    }


def formatear_resultados_para_modelo(consulta, nuevos):
    if not nuevos:
        return (
            f"No se encontraron resultados para «{consulta}». Dilo con claridad "
            "y responde con lo que sepas, avisando de que puede estar desactualizado."
        )
    partes = [f"Resultados de la búsqueda «{consulta}»:"]
    for f in nuevos:
        partes.append(
            f"\n[{f['id']}] {f['title']} ({f['domain']})\n"
            f"URL: {f['url']}\nExtracto: {f['snippet']}"
        )
    partes.append(
        "\nUsa estos datos y cita cada afirmación con su número entre corchetes, p. ej. [1]."
    )
    return "\n".join(partes)


def chat_eventos(mensajes_cliente, usar_web, ip, idioma=None):
    """
    Generador. Va emitiendo eventos y termina con uno de tipo 'done':
      start · search · results · search_error · limit · writing · done
    """
    mensajes = preparar_mensajes(mensajes_cliente)
    web_error = None

    web_disponible = bool(usar_web)
    if web_disponible and proveedor_busqueda() is None:
        # Sin buscador: el chat funciona igual, solo que sin internet.
        # (No molestamos al usuario; solo avisamos en los logs del servidor.)
        web_disponible = False
        print("⚠️ Búsqueda web desactivada: falta la variable TAVILY_API_KEY en Render.")

    conversacion = [
        {"role": "system", "content": construir_system_prompt(web_disponible, idioma)}
    ] + mensajes

    fuentes = []          # todas las fuentes de esta respuesta (id global)
    url_a_fuente = {}
    busquedas = []        # [{query, results}]
    total_busquedas = 0

    yield {"type": "start"}

    for ronda in range(BUSQUEDA_MAX_RONDAS + 1):
        usar_herramienta = web_disponible and ronda < BUSQUEDA_MAX_RONDAS

        try:
            msg = yield from ronda_modelo(conversacion, [HERRAMIENTA_WEB] if usar_herramienta else None)
        except ErrorNVIDIA as e:
            # Si falla justo al usar herramientas (p. ej. llamada mal formada),
            # reintentamos una vez sin búsqueda en lugar de dar error.
            if usar_herramienta and e.status == 400:
                web_disponible = False
                web_error = web_error or "No se pudo usar la búsqueda en la web en esta respuesta."
                conversacion[0]["content"] = construir_system_prompt(False, idioma)
                msg = yield from ronda_modelo(conversacion, None)
            else:
                raise

        llamadas = msg.get("tool_calls") or []

        if llamadas and usar_herramienta and (msg.get("content") or "").strip():
            yield {"type": "reset"}  # texto suelto antes de la herramienta: el navegador lo borra

        if not llamadas or not usar_herramienta:
            texto = limpiar_respuesta(msg.get("content")) or "No pude procesar la respuesta."
            if msg.get("finish_reason") == "length":
                texto += "\n\n> ⚠️ **Ojo:** la respuesta se ha cortado por el límite de longitud. Escribe «continúa» para que siga."
            yield {
                "type": "done",
                "reply": texto,
                "sources": [fuente_publica(f) for f in fuentes],
                "searches": busquedas,
                "searched": bool(busquedas),
                "web_error": web_error,
            }
            return

        # --- El modelo quiere buscar ---
        conversacion.append({
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": llamadas,
        })

        for llamada in llamadas:
            funcion = llamada.get("function") or {}
            id_llamada = llamada.get("id") or ""

            if funcion.get("name") != "buscar_en_web":
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": "Herramienta no disponible.",
                })
                continue

            try:
                args = json.loads(funcion.get("arguments") or "{}")
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            consulta = limpiar_texto(args.get("query"))[:200]
            recency = args.get("recency")

            if not consulta:
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": "Consulta vacía. Responde sin buscar.",
                })
                continue

            if not web_disponible:
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": "La búsqueda en la web no está disponible ahora. Responde sin buscar.",
                })
                continue

            if total_busquedas >= BUSQUEDAS_MAX_POR_RESPUESTA:
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": "Ya se hicieron suficientes búsquedas. Responde con lo que tienes.",
                })
                continue

            permitido, motivo = permitir_busqueda(ip)
            if not permitido:
                web_error = motivo
                web_disponible = False
                yield {"type": "limit", "reason": motivo}
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": f"{motivo} Responde sin buscar y avisa de que la información puede estar desactualizada.",
                })
                continue

            total_busquedas += 1
            yield {"type": "search", "query": consulta}

            try:
                resultados = buscar_en_web(consulta, recency)
            except BusquedaError as e:
                web_error = str(e)
                yield {"type": "search_error", "query": consulta, "error": str(e)}
                conversacion.append({
                    "role": "tool", "tool_call_id": id_llamada,
                    "content": f"Error buscando: {e}. Responde sin buscar.",
                })
                continue

            # Ids globales: cada fuente conserva el mismo número en todas las búsquedas de la respuesta
            # (antes las fuentes nuevas conservaban su id local 1..5 y se repetían entre búsquedas).
            todos = []
            for r in resultados:
                if not r.get("url"):
                    continue
                if r["url"] in url_a_fuente:
                    r["id"] = url_a_fuente[r["url"]]
                else:
                    r["id"] = len(fuentes) + 1
                    url_a_fuente[r["url"]] = r["id"]
                    fuentes.append(r)
                todos.append(r)

            busquedas.append({"query": consulta, "results": len(todos)})
            yield {"type": "results", "query": consulta, "sources": [fuente_publica(f) for f in todos]}

            # Se le pasan al modelo TODOS los resultados (también los ya vistos), con su id global.
            # Antes, si una búsqueda solo repetía fuentes, el modelo recibía «no se encontraron resultados».
            texto_resultados = formatear_resultados_para_modelo(consulta, todos)
            conversacion.append({
                "role": "tool", "tool_call_id": id_llamada,
                "content": texto_resultados,
            })


def construir_system_prompt(web_disponible, idioma=None):
    base = (
        "Eres TOOLBOX AI, un asistente útil, honesto y conciso. "
        "Respondes en el idioma del usuario (o español por defecto). "
        "Puedes usar Markdown cuando mejore la lectura: títulos, listas, **negrita**, "
        "==resaltado==, ++subrayado++, ~~tachado~~, tablas, listas de tareas, "
        "citas con avisos (> 💡 **Consejo:**, > ⚠️ **Ojo:**, > ℹ️ **Nota:**), "
        "bloques de código con lenguaje, y esquemas visuales (```esquema con tema central "
        "en la primera línea y ramas con sangría de 2 espacios). "
        "No uses más de un esquema por respuesta salvo que lo pidan. "
        "Si el usuario solo conversa o hace una pregunta corta, responde en texto natural sin formato pesado."
    )
    if web_disponible:
        base += (
            "\n\nTIENES ACCESO A BÚSQUEDA WEB: usa la herramienta 'buscar_en_web' cuando "
            "necesites información actual, noticias, precios, documentación reciente, etc. "
            "Cita cada dato con su número entre corchetes [1], [2]... "
            "No busques para conocimiento general o preguntas triviales."
        )
    base += linea_idioma(idioma)
    return base


def extraer_peticion(data):
    """Extrae (messages, ultimo_texto) del JSON entrante (compatibilidad varios formatos)."""
    messages = data.get("messages") or data.get("history") or []
    ultimo_texto = (
        data.get("prompt")
        or data.get("message")
        or data.get("text")
        or (messages[-1].get("content") if messages and isinstance(messages[-1], dict) else "")
        or ""
    )
    return messages, str(ultimo_texto)


def sse(evento):
    return f"data: {json.dumps(evento, ensure_ascii=False)}\n\n"


# ============================================================
# API DE IA — CON STREAMING (la usa TOOLBOX AI)
# ============================================================

@app.route("/api/ai/stream", methods=["POST"])
def ai_stream():

    if not nvidia_client_ok:
        return jsonify({"ok": False, "error": "Ninguna IA está configurada en el servidor."}), 500

    data = request.get_json(silent=True) or {}
    messages, ultimo_texto = extraer_peticion(data)
    mensajes = preparar_mensajes(messages, ultimo_texto)
    usar_web = bool(data.get("web", True))
    ip = ip_cliente()
    idioma = data.get("lang")

    def generar():
        try:
            for evento in chat_eventos(mensajes, usar_web, ip, idioma):
                yield sse(evento)
        except Exception as error:
            print(traceback.format_exc())
            yield sse({"type": "error", "error": mensaje_error_amigable(error)})

    return Response(
        stream_with_context(generar()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


# ============================================================
# API DE INTELIGENCIA ARTIFICIAL (JSON de siempre)
# ============================================================

@app.route("/api/ai", methods=["POST"])
@app.route("/api/chat", methods=["POST"])
def ai():

    if not nvidia_client_ok:
        return jsonify({
            "ok": False,
            "error": "Ninguna IA está configurada en el servidor."
        }), 500

    try:

        data = request.get_json(silent=True) or {}
        messages, ultimo_texto = extraer_peticion(data)
        modo = str(data.get("mode", "normal"))

        sources = []
        searches = []
        searched = False
        web_error = None

        if modo == "normal":
            # Chat normal: roles reales y, si lo pides con "web": true, búsqueda
            mensajes = preparar_mensajes(messages, ultimo_texto)
            final = None
            for evento in chat_eventos(mensajes, bool(data.get("web", False)), ip_cliente(), data.get("lang")):
                if evento["type"] == "done":
                    final = evento
            texto_ia = final["reply"]
            sources = final["sources"]
            searches = final["searches"]
            searched = final["searched"]
            web_error = final["web_error"]

        else:
            # Herramientas de texto (corrector, simplificador, humanizador…):
            # funcionan igual que siempre.
            historial_texto = construir_conversacion(messages)

            if not historial_texto.strip():
                historial_texto = f"\n\nUSUARIO:\n{ultimo_texto}"

            prompt_final = (
                "Historial de referencia de la conversación:\n"
                f"{historial_texto}\n\n"
                "TOOLBOX AI:"
            )

            msg = llamar_nvidia([
                {"role": "system", "content": SYSTEM_PROMPT + linea_idioma(data.get("lang"))},
                {"role": "user", "content": prompt_final},
            ], timeout=30)

            texto_ia = msg.get("content") or "No pude procesar la respuesta."

        messages = list(messages)
        messages.append({
            "role": "assistant",
            "content": texto_ia,
            "sender": "toolbox",
            "text": texto_ia
        })

        return jsonify({
            "ok": True,
            "status": "success",
            "success": True,
            "resultado": texto_ia,
            "response": texto_ia,
            "text": texto_ia,
            "content": texto_ia,
            "message": texto_ia,
            "reply": texto_ia,
            "sources": sources,
            "searches": searches,
            "searched": searched,
            "web_error": web_error,
            "messages": messages,
            "choices": [
                {
                    "message": {"content": texto_ia, "role": "assistant"},
                    "text": texto_ia
                }
            ],
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": texto_ia}],
                        "role": "model"
                    }
                }
            ]
        })

    except Exception as error:

        print(traceback.format_exc())

        return jsonify({
            "ok": False,
            "error": mensaje_error_amigable(error)
        }), 500


# ============================================================
# FUNCIONES DE IA MEJORADA
# ============================================================

def allowed_file(filename):
    """Verifica si la extensión del archivo está permitida"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def extraer_texto_archivo(filepath):
    """Extrae texto de diferentes tipos de archivos"""
    extension = filepath.rsplit('.', 1)[1].lower()

    try:
        if extension in ('txt', 'md'):
            with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
                return f.read()
        elif extension == 'pdf':
            try:
                import fitz  # PyMuPDF
                doc = fitz.open(filepath)
                texto = ""
                for page in doc:
                    texto += page.get_text()
                doc.close()
                return texto
            except Exception:
                return ""
        elif extension in ('doc', 'docx'):
            try:
                import docx
                doc = docx.Document(filepath)
                return "\n".join([p.text for p in doc.paragraphs])
            except Exception:
                return ""
        else:
            return ""
    except Exception:
        return ""


# Prompts del sistema para herramientas de texto
SYSTEM_PROMPT = (
    "Eres TOOLBOX AI, un asistente experto en procesamiento de texto. "
    "Recibes un texto del usuario y debes transformarlo según la herramienta solicitada. "
    "Mantén siempre el significado original. No añadas información nueva. "
    "No saludes, no te despidas, no expliques qué hiciste. "
    "Devuelve ÚNICAMENTE el texto transformado."
)


# --- Corrector ---
PROMPT_CORRECTOR = (
    "Corrige el texto del usuario: ortografía, tildes, puntuación, mayúsculas/minúsculas, "
    "gramática, concordancia, tipografía y errores de escritura. "
    "Mantén exactamente el significado, párrafos y formato original. "
    "Devuelve solo el texto corregido."
)

# --- Simplificador ---
PROMPT_SIMPLIFICADOR = (
    "Simplifica el texto del usuario: explica lo mismo con palabras sencillas, "
    "frases más cortas, ejemplos cotidianos si ayudan. Mantén TODA la información importante. "
    "No inventes, no cambies el significado. Devuelve solo el texto simplificado."
)

# --- Humanizador ---
PROMPT_HUMANIZADOR_BASE = (
    "Reescribe el texto con total libertad de redacción. No hagas sustituciones palabra por palabra: "
    "construye una versión nueva, natural y coherente. "
    "Evita abusar de conectores formales (\"en primer lugar\", \"por consiguiente\", \"en conclusión\", etc.). "
    "Prefiere vocabulario natural: \"usar\" sobre \"utilizar\", \"hacer\" sobre \"realizar\", "
    "\"después\" sobre \"posteriormente\", \"porque\" sobre \"debido a que\". "
    "Puedes cambiar orden de ideas, fusionar/dividir frases, eliminar repeticiones. "
    "El resultado debe leer como texto independiente, no como traducción. "
    "Mantén significado, datos, nombres y idioma original."
)

ESTILOS_HUMANIZADOR = {
    "simple": "Usa un español sencillo, directo y natural. Prioriza palabras habituales, frases claras y lectura fácil. No rebajes precisión ni elimines información.",
    "pro": "Usa redacción profesional y, cuando corresponda, académica. Precisa, clara y seria, pero sin sonar rígida, excesivamente formal o mecánica.",
}


# --- Planificador ---
PROMPT_PLANIFICADOR = (
    "Planifica mi semana. No uses Pomodoros.\n\n"
    "TAREAS:\n{tasks}\n\n"
    "HORARIOS:\n{availability}\n\n"
    "REGLAS:\n"
    "- Respeta exactamente los horarios.\n"
    "- Prioriza fechas límite y exámenes cercanos.\n"
    "- Respeta las duraciones indicadas; si falta duración, estima una razonable.\n"
    "- Divide tareas largas si hace falta.\n"
    "- No llenes todo: deja tiempo libre.\n"
    "- No solapes bloques.\n"
    "- Si no cabe todo, programa primero lo prioritario y manda el resto a pending.\n"
    "- Usa bloques normales como 16:00-17:30.\n"
    "- Devuelve SOLO JSON válido, sin Markdown.\n\n"
    "FORMATO:\n"
    "{\"title\":\"Semana organizada\",\"summary\":\"breve\",\"days\":["
    "{\"day\":\"Lunes\",\"blocks\":[{\"task\":\"Matemáticas\",\"start\":\"16:00\",\"end\":\"17:30\",\"priority\":\"alta\",\"deadline\":\"viernes\",\"note\":\"\"}]},"
    "{\"day\":\"Martes\",\"blocks\":[]},{\"day\":\"Miércoles\",\"blocks\":[]},"
    "{\"day\":\"Jueves\",\"blocks\":[]},{\"day\":\"Viernes\",\"blocks\":[]},"
    "{\"day\":\"Sábado\",\"blocks\":[]},{\"day\":\"Domingo\",\"blocks\":[]}],"
    "\"insights\":[],\"pending\":[]}"
)


# ============================================================
# UPLOAD Y ANÁLISIS DE DOCUMENTOS
# ============================================================

@app.route('/api/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({"ok": False, "error": "No se envió archivo"}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({"ok": False, "error": "Nombre de archivo vacío"}), 400

    if not allowed_file(file.filename):
        return jsonify({"ok": False, "error": "Tipo de archivo no permitido"}), 400

    # Nombre único en disco: dos subidas a la vez con el mismo nombre se pisaban, y un nombre como
    # «日本.txt» se quedaba en «txt» (sin extensión) y la subida fallaba con un error 500.
    extension = file.filename.rsplit('.', 1)[1].lower()
    filename = secure_filename(file.filename) or f"archivo.{extension}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], f"{uuid.uuid4().hex}.{extension}")
    file.save(filepath)

    texto = extraer_texto_archivo(filepath)

    # Limpiar archivo tras extraer texto
    try:
        os.remove(filepath)
    except Exception:
        pass

    if not texto.strip():
        return jsonify({"ok": False, "error": "No se pudo extraer texto del archivo"}), 400

    return jsonify({
        "ok": True,
        "filename": filename,
        "text": texto[:50000],  # límite 50k chars
        "length": len(texto)
    })


@app.route('/api/analyze-document', methods=['POST'])
def analyze_document():
    data = request.get_json(silent=True) or {}
    texto = data.get("text", "")
    pregunta = data.get("question", "")

    if not texto.strip():
        return jsonify({"ok": False, "error": "Texto vacío"}), 400

    if not nvidia_client_ok:
        return jsonify({"ok": False, "error": "Ninguna IA está configurada en el servidor."}), 500

    try:
        if pregunta.strip():
            prompt = f"Documento:\n{texto[:30000]}\n\nPregunta: {pregunta}\n\nResponde basándote solo en el documento."
        else:
            prompt = f"Resume este documento en 5-8 puntos clave, con ==lo esencial resaltado==:\n\n{texto[:30000]}"

        msg = llamar_nvidia([
            {"role": "system", "content": "Eres un analista de documentos. Responde basándote solo en el texto proporcionado."},
            {"role": "user", "content": prompt}
        ], timeout=60)

        respuesta = msg.get("content") or "No se pudo analizar."

        return jsonify({"ok": True, "result": respuesta})

    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": mensaje_error_amigable(e)}), 500


# ============================================================
# GENERACIÓN DE IMÁGENES (placeholder)
# ============================================================

@app.route('/api/generate-image', methods=['POST'])
def generate_image():
    return jsonify({
        "ok": False,
        "error": "Generación de imágenes no disponible en esta versión."
    }), 501


# ============================================================
# RESUMEN DE CONVERSACIÓN
# ============================================================

@app.route('/api/summarize-conversation', methods=['POST'])
def summarize_conversation():
    data = request.get_json(silent=True) or {}
    messages = data.get("messages", [])

    if not messages:
        return jsonify({"ok": False, "error": "Sin mensajes"}), 400

    if not nvidia_client_ok:
        return jsonify({"ok": False, "error": "Ninguna IA está configurada en el servidor."}), 500

    try:
        texto = construir_conversacion(messages)
        prompt = f"Resume esta conversación en 3-5 puntos clave con ==resaltado==:\n\n{texto}"

        msg = llamar_nvidia([
            {"role": "system", "content": "Eres un resumidor experto. Extrae lo esencial."},
            {"role": "user", "content": prompt}
        ], timeout=30)

        respuesta = msg.get("content") or "No se pudo resumir."

        return jsonify({"ok": True, "summary": respuesta})

    except Exception as e:
        print(traceback.format_exc())
        return jsonify({"ok": False, "error": mensaje_error_amigable(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))