"""Envío de correos (verificación de email). Cuatro formas, la primera que esté configurada:

  G) Google Apps Script (GRATIS): GAS_MAIL_URL + GAS_MAIL_SECRET   (sale desde TU Gmail, ~100 correos/día; sin dominio ni tarjeta)
  A) Brevo (API web):  BREVO_API_KEY + MAIL_FROM     (gratis 300/día; vale un remitente verificado, sin dominio propio)
  B) Resend (API web): RESEND_API_KEY + MAIL_FROM    (necesita un dominio propio verificado para escribir a cualquiera)
  C) SMTP:             SMTP_HOST, SMTP_PORT (587 por defecto), SMTP_USER, SMTP_PASSWORD  [+ MAIL_FROM opcional]

OJO: Render GRATIS bloquea las conexiones SMTP salientes a los puertos 25, 465 y 587. En Render gratis usa A o B
(van por HTTPS, que no está bloqueado).

Sin ninguna de las dos, no se envía nada y la verificación no se exige (para no dejar a nadie fuera).
"""
import os
import ssl
import smtplib
import threading
from email.message import EmailMessage


def _sender():
    return os.environ.get("MAIL_FROM", "").strip() or os.environ.get("SMTP_USER", "").strip()


GAS_PREFIXES = ("https://script.google.com/macros/s/", "https://script.google.com/a/macros/")


def provider():
    if os.environ.get("GAS_MAIL_URL", "").strip().startswith(GAS_PREFIXES) and os.environ.get("GAS_MAIL_SECRET", "").strip():
        return "gas"
    if os.environ.get("BREVO_API_KEY", "").strip() and os.environ.get("MAIL_FROM", "").strip():
        return "brevo"
    if os.environ.get("RESEND_API_KEY", "").strip() and os.environ.get("MAIL_FROM", "").strip():
        return "resend"
    if os.environ.get("SMTP_HOST", "").strip() and _sender():
        return "smtp"
    return None


def configured() -> bool:
    return provider() is not None


def send(to: str, subject: str, text: str, html: str = None) -> bool:
    prov = provider()
    try:
        if prov == "gas":
            import requests
            r = requests.post(os.environ["GAS_MAIL_URL"].strip(), timeout=30, allow_redirects=True, json={
                "secret": os.environ["GAS_MAIL_SECRET"].strip(), "to": to, "subject": subject,
                "text": text, "html": html or "", "name": "TOOLBOX"})
            try:
                res = r.json()
            except Exception:
                print(f"[MAIL] Apps Script no devolvió JSON (HTTP {r.status_code}). Revisa que la implementación tenga acceso para 'Cualquier usuario'.")
                return False
            if r.status_code != 200 or not res.get("ok"):
                print(f"[MAIL] Apps Script rechazó el envío: {str(res)[:200]}")
                return False
            return True
        if prov == "brevo":
            import requests
            from email.utils import parseaddr
            name, addr = parseaddr(_sender())
            body = {"sender": {"name": name or "TOOLBOX", "email": addr}, "to": [{"email": to}],
                    "subject": subject, "textContent": text}
            if html:
                body["htmlContent"] = html
            r = requests.post("https://api.brevo.com/v3/smtp/email", json=body, timeout=15,
                              headers={"api-key": os.environ["BREVO_API_KEY"].strip(), "accept": "application/json"})
            if r.status_code not in (200, 201, 202):
                print(f"[MAIL] Brevo respondió {r.status_code}: {r.text[:200]}")
                return False
            return True
        if prov == "resend":
            import requests
            body = {"from": _sender(), "to": [to], "subject": subject, "text": text}
            if html:
                body["html"] = html
            r = requests.post("https://api.resend.com/emails", json=body, timeout=15,
                              headers={"Authorization": "Bearer " + os.environ["RESEND_API_KEY"].strip()})
            if r.status_code not in (200, 201):
                print(f"[MAIL] Resend respondió {r.status_code}: {r.text[:200]}")
                return False
            return True
        if prov == "smtp":
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = _sender(), to, subject
            msg.set_content(text)
            if html:
                msg.add_alternative(html, subtype="html")
            host, port = os.environ["SMTP_HOST"].strip(), int(os.environ.get("SMTP_PORT", "587") or 587)
            user, pw = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_PASSWORD", "")
            ctx = ssl.create_default_context()
            if port == 465:
                srv = smtplib.SMTP_SSL(host, port, timeout=15, context=ctx)
            else:
                srv = smtplib.SMTP(host, port, timeout=15)
                srv.starttls(context=ctx)
            try:
                if user:
                    srv.login(user, pw)
                srv.send_message(msg)
            finally:
                try:
                    srv.quit()
                except Exception:
                    pass
            return True
    except Exception as e:
        hint = " (Render gratis bloquea SMTP en 25/465/587: usa Brevo o Resend por API)" if prov == "smtp" and os.environ.get("RENDER") else ""
        print(f"[MAIL] No se pudo enviar el correo ({type(e).__name__}): {str(e)[:200]}{hint}")
        return False
    print("[MAIL] Correo no configurado: no se envía nada.")
    return False


def send_async(to: str, subject: str, text: str, html: str = None) -> None:
    """En segundo plano: registrarse no debe esperar (ni fallar) por el servidor de correo."""
    threading.Thread(target=send, args=(to, subject, text, html), daemon=True).start()
