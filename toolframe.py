"""Interfaz de las herramientas de la comunidad.

Las herramientas NO traen su propio CSS: TOOLBOX les pone el suyo (mismo estilo que la web, claro/oscuro).
El autor solo coloca elementos HTML (ya estilizados) y, si quiere, clases del kit `tb-*`.

Se impone en tres capas:
  1. validate_tool_html(): rechaza al subir <style>, <link>, style="...", on*="...", clases fuera del kit, etc.
  2. render_document(): arma el documento con el CSS del kit y las cabeceras CSP (style-src solo con nonce de TOOLBOX).
  3. El iframe va aislado (sandbox, sin red, sin acceso a la página).
"""
import re
import secrets
from html.parser import HTMLParser

ALLOWED_CLASSES = {
    "tb-title", "tb-sub", "tb-card", "tb-row", "tb-col", "tb-grid", "tb-field", "tb-btn", "tb-btn-primary",
    "tb-output", "tb-stat", "tb-muted", "tb-badge", "tb-divider", "tb-center", "tb-right",
}

KIT_CSS = r'''
:root{color-scheme:dark;--bg:#111412;--card:#1a1d1b;--ink:#f1f2ee;--muted:#9aa39d;--line:#2b302d;--line-strong:#3a403c;--icon-bg:#232825;--accent:#e07a56;--bad:#e5695c;--ok:#3fb27f;--chip-bg:#f1f2ee;--chip-fg:#121614}
body.light{color-scheme:light;--bg:#f4f5f2;--card:#ffffff;--ink:#121614;--muted:#5a635e;--line:#dcdfd8;--line-strong:#c2c7bf;--icon-bg:#edefea;--accent:#c85f3c;--bad:#b83b30;--ok:#1f8a5b;--chip-bg:#121614;--chip-fg:#ffffff}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--card);color:var(--ink);font:15px/1.55 Inter,"Segoe UI",system-ui,-apple-system,sans-serif;padding:20px}
.tb-tool{max-width:760px;margin:0 auto}
h1,h2,h3,.tb-title{margin:0 0 8px;font-weight:700;letter-spacing:-.02em;line-height:1.2}
h1,.tb-title{font-size:26px}h2{font-size:20px}h3{font-size:16px}
p{margin:0 0 12px}
.tb-sub,.tb-muted{color:var(--muted)}
a{color:var(--accent)}
label{display:block;margin:0 0 6px;font-size:13px;font-weight:600}
input,select,textarea{display:block;width:100%;height:42px;padding:0 12px;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--ink);font:inherit}
textarea{height:auto;min-height:110px;padding:10px 12px;resize:vertical}
input[type=checkbox],input[type=radio]{display:inline-block;width:auto;height:auto;margin-right:6px}
input[type=range]{padding:0;height:28px}
input:hover,select:hover,textarea:hover{border-color:var(--line-strong)}
input:focus-visible,select:focus-visible,textarea:focus-visible,button:focus-visible,a:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button,.tb-btn{display:inline-flex;align-items:center;justify-content:center;height:40px;padding:0 16px;border:1px solid var(--line);border-radius:10px;background:var(--bg);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
button:hover,.tb-btn:hover{border-color:var(--line-strong)}
button:disabled{opacity:.55;cursor:not-allowed}
.tb-btn-primary{background:var(--chip-bg);color:var(--chip-fg);border-color:transparent}
.tb-btn-primary:hover{opacity:.9;border-color:transparent}
.tb-card{padding:18px;border:1px solid var(--line);border-radius:14px;background:var(--bg)}
.tb-row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.tb-col{display:flex;flex-direction:column;gap:10px}
.tb-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.tb-field{margin-bottom:14px}
.tb-output{padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--bg);font:13px/1.55 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.tb-stat{font-size:34px;font-weight:700;letter-spacing:-.03em;line-height:1.1}
.tb-badge{display:inline-block;padding:2px 10px;border:1px solid var(--line-strong);border-radius:20px;font-size:12px;font-weight:600}
.tb-divider{height:1px;border:0;background:var(--line);margin:18px 0}
.tb-center{text-align:center}
.tb-right{margin-left:auto}
hr{height:1px;border:0;background:var(--line);margin:18px 0}
table{width:100%;border-collapse:collapse;font-size:14px}
th{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);text-align:left}
th,td{padding:9px 10px;border-bottom:1px solid var(--line)}
code,pre,kbd{font:13px ui-monospace,Consolas,monospace;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:1px 6px}
pre{padding:12px;overflow:auto;white-space:pre-wrap}
progress,meter{width:100%}
canvas,svg,img,video{max-width:100%}
details{border:1px solid var(--line);border-radius:10px;padding:10px 14px}
summary{cursor:pointer;font-weight:600}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
'''

FORBIDDEN_TAGS = {
    "style": "No se permite <style>: TOOLBOX pone la interfaz.",
    "link": "No se permite <link>.", "meta": "No se permite <meta>.", "base": "No se permite <base>.",
    "iframe": "No se permiten iframes.", "frame": "No se permiten frames.", "frameset": "No se permiten frames.",
    "object": "No se permite <object>.", "embed": "No se permite <embed>.", "applet": "No se permite <applet>.",
    "html": "Escribe solo el contenido: sin <html>, <head> ni <body>.",
    "head": "Escribe solo el contenido: sin <html>, <head> ni <body>.",
    "body": "Escribe solo el contenido: sin <html>, <head> ni <body>.",
}
URL_ATTRS = {"src", "href", "action", "poster", "data", "formaction", "xlink:href"}
JS_RULES = [
    (r"\.style\b", "No se puede cambiar el estilo desde JavaScript (.style): la interfaz la pone TOOLBOX."),
    (r"\bcssText\b", "No se puede cambiar el estilo desde JavaScript (cssText)."),
    (r"setAttribute\s*\(\s*['\"`]\s*style", "No se puede poner el atributo style desde JavaScript."),
    (r"\b(insertRule|deleteRule|adoptedStyleSheets|styleSheets)\b", "No se pueden crear ni modificar hojas de estilo."),
    (r"createElement\s*\(\s*['\"`]\s*(style|link|iframe|script)\b", "No se pueden crear elementos <style>, <link>, <iframe> ni <script>."),
    (r"<\s*(style|link|iframe)\b", "No se pueden insertar <style>, <link> ni <iframe> desde JavaScript."),
    (r"\bdocument\.write", "No se permite document.write."),
]
SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.I | re.S)


class _Checker(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.errors = []

    def err(self, msg):
        if msg not in self.errors:
            self.errors.append(msg)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in FORBIDDEN_TAGS:
            self.err(FORBIDDEN_TAGS[tag])
        for name, value in attrs:
            name = (name or "").lower(); value = value or ""
            if name == "style":
                self.err("No se permite el atributo style: la interfaz la pone TOOLBOX (usa las clases tb-*).")
            elif name.startswith("on"):
                self.err("No se permiten atributos como onclick: usa addEventListener en tu <script>.")
            elif name == "class":
                bad = [c for c in value.split() if c not in ALLOWED_CLASSES]
                if bad:
                    self.err("Clases no permitidas: " + ", ".join(bad[:5]) + ". Solo se pueden usar las del kit (" + ", ".join(sorted(ALLOWED_CLASSES)) + ").")
            elif name == "srcset":
                self.err("No se permite srcset.")
            elif name in URL_ATTRS and not re.match(r"^\s*(#|data:)", value, re.I):
                self.err("Solo se permiten enlaces internos (#...) y recursos incrustados (data:): no hay red.")


def validate_tool_html(code: str) -> list:
    """Lista de problemas (vacía si el código respeta la interfaz de TOOLBOX)."""
    chk = _Checker()
    scripts = []
    for m in SCRIPT_RE.finditer(code or ""):
        if re.search(r"\bsrc\s*=", m.group(1), re.I):
            chk.err("No se permiten scripts externos (<script src>): todo el código va dentro de la herramienta.")
        scripts.append(m.group(2))
    body = SCRIPT_RE.sub("", code or "")
    try:
        chk.feed(body); chk.close()
    except Exception:
        chk.err("El HTML no se pudo leer: revisa que las etiquetas estén bien cerradas.")
    js = "\n".join(scripts)
    for pat, msg in JS_RULES:
        if re.search(pat, js, re.I):
            chk.err(msg)
    return chk.errors[:10]


def csp(nonce: str, header: bool = True) -> str:
    parts = [f"default-src 'none'", f"script-src 'nonce-{nonce}'", f"style-src 'nonce-{nonce}'",
             "img-src data: blob:", "font-src data:", "media-src data: blob:", "form-action 'none'", "base-uri 'none'"]
    if header:  # estas dos solo valen como cabecera HTTP, no en <meta>
        parts += ["frame-ancestors 'self'", "sandbox allow-scripts allow-forms"]
    return "; ".join(parts)


def render_document(code: str, theme: str = "dark", nonce: str = None, meta_csp: bool = False):
    """Documento completo de la herramienta con el kit de TOOLBOX. Devuelve (html, nonce)."""
    nonce = nonce or secrets.token_urlsafe(16)
    scripts = [m.group(2) for m in SCRIPT_RE.finditer(code or "")]
    body = SCRIPT_RE.sub("", code or "")
    meta = f'<meta http-equiv="Content-Security-Policy" content="{csp(nonce, header=False)}">' if meta_csp else ""
    cls = "light" if theme == "light" else ""
    author = "".join(f'<script nonce="{nonce}">{s}</script>' for s in scripts)
    page = (f'<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'{meta}<style nonce="{nonce}">{KIT_CSS}</style></head><body class="{cls}"><main class="tb-tool">{body}</main>'
            f'<script nonce="{nonce}">addEventListener("message",function(e){{if(e.data&&e.data.tbTheme)document.body.classList.toggle("light",e.data.tbTheme==="light")}});</script>'
            f'{author}</body></html>')
    return page, nonce


EXAMPLE_CODE = '''<h1>Contador de palabras</h1>
<p class="tb-sub">Escribe o pega un texto y mira cuántas palabras y caracteres tiene.</p>

<div class="tb-field">
  <label for="txt">Tu texto</label>
  <textarea id="txt" placeholder="Escribe aquí..."></textarea>
</div>

<div class="tb-grid">
  <div class="tb-card"><div class="tb-stat" id="w">0</div><div class="tb-muted">palabras</div></div>
  <div class="tb-card"><div class="tb-stat" id="c">0</div><div class="tb-muted">caracteres</div></div>
</div>

<script>
  const txt = document.getElementById('txt');
  txt.addEventListener('input', () => {
    const s = txt.value.trim();
    document.getElementById('w').textContent = s ? s.split(/\\s+/).length : 0;
    document.getElementById('c').textContent = txt.value.length;
  });
</script>'''
