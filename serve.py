"""تشغيل إنتاجي عبر Waitress — مناسب للنشر خلف دومين و HTTPS.

الاستخدام:
    python serve.py
    HOST=0.0.0.0 PORT=8000 python serve.py   (Linux)
    $env:HOST="0.0.0.0"; $env:PORT="8000"; python serve.py   (PowerShell)

ثم وجّه الدومين إلى هذا المنفذ عبر Caddy أو Nginx أو Cloudflare Tunnel.
"""

import os

from waitress import serve

from attendance import create_app

app = create_app()

if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    threads = int(os.environ.get("THREADS", "8"))
    print(f"[مشوار] يعمل الآن على http://{host}:{port} — لا تغلقه أثناء الاستخدام.")
    serve(app, host=host, port=port, threads=threads)
