# -*- coding: utf-8 -*-
"""
main_app.py — Fard PDF Portal (Main Entry Point)
================================================
ਇਹ ਫਾਈਲ ਸਾਰੀਆਂ ਮਾਡਿਊਲ ਫਾਈਲਾਂ ਨੂੰ import ਕਰਕੇ Flask App ਨੂੰ ਚਲਾਉਂਦੀ ਹੈ।
- config: app, paths, env
- sheets_db: Google Sheets
- auth: register/login/OTP/PIN
- receipt_engine: Receipt PDF + UPI QR + Recharge
- fard_engine: Fard PDF processing + /api/preview + /upload
- telegram_bot: Telegram webhook + Auto/Manual recharge

ਬਾਕੀ routes (/, /healthz, PWA, keep-alive) ਇੱਥੇ ਹਨ।
"""

import os
import time
import threading

import requests
from flask import send_from_directory, send_file, jsonify

# ================= CORE APP =================
from config import (
    app,
    BASE_DIR,
    FARD_PATH,
    RECEIPT_TEMPLATE_PATH,
    QR_IMAGE_PATH,
    APPS_SCRIPT_URL,
    TELEGRAM_BOT_TOKEN,
    UPI_ID,
    COOKIE_SECURE,
    COOKIE_SAMESITE,
)

# ================= REGISTER MODULES (IMPORT = ROUTES REGISTER) =================
# ਹਰ import ਨਾਲ ਉਸ ਫਾਈਲ ਦੇ @app.route(...) routes automatically register ਹੋ ਜਾਂਦੇ ਹਨ।

import sheets_db          # noqa: F401  (DB layer — ਕੋਈ route ਨਹੀਂ, ਪਰ import ਜ਼ਰੂਰੀ)
import auth               # noqa: F401  (Register/Login/OTP/PIN)
import receipt_engine     # noqa: F401  (Receipt + Recharge + QR)
import fard_engine        # noqa: F401  (/api/preview, /upload)
import telegram_bot       # noqa: F401  (/telegram/webhook)


# ================= RENDER KEEP-ALIVE =================
_keep_alive_started = False


def _keep_alive_loop():
    url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not url:
        return
    ping_url = url.rstrip("/") + "/healthz"
    time.sleep(20)
    while True:
        try:
            requests.get(ping_url, timeout=30)
        except Exception:
            pass
        time.sleep(600)


def start_keep_alive():
    global _keep_alive_started
    if _keep_alive_started:
        return
    if os.environ.get("RENDER_EXTERNAL_URL"):
        _keep_alive_started = True
        t = threading.Thread(target=_keep_alive_loop, daemon=True)
        t.start()


start_keep_alive()


# ================= HOME (index.html) =================
@app.route("/")
def home():
    # templates/ ਜਾਂ root ਤੋਂ index.html ਸਰਵ ਕਰੋ
    for folder in (BASE_DIR / "templates", BASE_DIR):
        path = folder / "index.html"
        if path.is_file():
            return send_from_directory(str(folder), "index.html")
    return jsonify({"ok": False, "error": "index.html not found"}), 404


# ================= HEALTHZ =================
@app.route("/healthz")
def healthz():
    return {
        "ok": True,
        "fard_ready": FARD_PATH.is_file(),
        "receipt_template_ready": RECEIPT_TEMPLATE_PATH.is_file(),
        "qr_png_ready": QR_IMAGE_PATH.is_file(),
        "apps_script": bool(APPS_SCRIPT_URL),
        "telegram": bool(TELEGRAM_BOT_TOKEN),
        "timezone": "IST (UTC+5:30)",
        "cookie_secure": COOKIE_SECURE,
        "cookie_samesite": COOKIE_SAMESITE,
        "upi_id_configured": bool(UPI_ID),
        "upi_id": UPI_ID or None,
        "pwa": {
            "manifest": (BASE_DIR / "static" / "manifest.webmanifest").is_file(),
            "sw": (BASE_DIR / "static" / "sw.js").is_file(),
            "assetlinks": (BASE_DIR / "static" / "assetlinks.json").is_file(),
        },
    }


# ================= PWA / APP LINKS =================
@app.route("/manifest.webmanifest")
def es_manifest():
    resp = app.send_static_file("manifest.webmanifest")
    resp.headers["Content-Type"] = "application/manifest+json"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@app.route("/sw.js")
def es_sw():
    resp = app.send_static_file("sw.js")
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/.well-known/assetlinks.json")
def es_assetlinks():
    resp = app.send_static_file("assetlinks.json")
    resp.headers["Content-Type"] = "application/json"
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


# ================= OPTIONAL: root level qr.png =================
@app.route("/qr.png")
def serve_qr_root():
    if QR_IMAGE_PATH.is_file():
        return send_file(str(QR_IMAGE_PATH), mimetype="image/png")
    return jsonify({"ok": False, "error": "qr.png not found"}), 404


# ================= RUN =================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
