"""Entry point server produksi Listener QRIS.

Env: HOST (0.0.0.0), PORT (8791), DB_PATH, ALLOW_REGISTRATION (1),
SESSION_TTL_DAYS (30).
"""
from __future__ import annotations

import os
from http.server import ThreadingHTTPServer

import db
import webhooks
from http_app import Handler


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8791"))
    db.conn().close()
    webhooks.start()
    print(f"Listener QRIS server jalan di http://{host}:{port} (db={db.DB_PATH})")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
