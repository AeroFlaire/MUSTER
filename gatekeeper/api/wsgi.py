"""MUSTER on a web host (always on, HTTPS from the host, nothing to run by hand).

The host starts this with gunicorn (see the Dockerfile). Settings come from environment variables:
  MUSTER_DB_KEY       64 hex characters. Encrypts the database. Lose it and the data is gone.
  MUSTER_EDIPI_KEY    32+ characters. Keys the ID hash. Never change it after people are registered.
  MUSTER_ADMIN_TOKEN  32+ characters. Typed into the Register page to add graders and the OIC.
  MUSTER_DB           where the database lives (a persistent disk), for example /data/muster_app.db
  MUSTER_SYNTHETIC    "1" to start with Arjo's fake cards registered (a public demo). Default "0".

Differences from start_app.ps1 / live_app.py --app (the laptop version):
  * the laptop-only demo tokens are never served (no admin token or demo gate in any page);
  * the admin token is the one you set, not a random one printed at start;
  * tokens for signed-in people are still in memory, so the host must run ONE process
    (gunicorn -w 1 with threads). A restart signs everyone out and nothing else is lost.
"""
import os
from pathlib import Path

from werkzeug.middleware.proxy_fix import ProxyFix

import live_app
import vault_bridge as bridge

_db = Path(os.environ.get("MUSTER_DB", live_app.DEFAULT_APP_DB))
_db.parent.mkdir(parents=True, exist_ok=True)
if not _db.exists():
    live_app.seed_app(_db, synthetic=os.environ.get("MUSTER_SYNTHETIC", "0") == "1")

_store, _ = live_app.app_tokens(_db)           # the random per-start tokens are thrown away
_admin_token = os.environ.get("MUSTER_ADMIN_TOKEN", "")
if len(_admin_token) < 32:
    raise SystemExit("Set MUSTER_ADMIN_TOKEN to a secret of at least 32 characters.")
_conn = bridge.connect(_db)
_admin_id = _conn.execute("SELECT id FROM app_user WHERE role = 'admin' ORDER BY id").fetchone()["id"]
_conn.close()
_store.add(_admin_token, "app admin", _admin_id)

app = live_app.create_live_app(_db, _store)    # DEMO_TOKENS is not set, so demo_tokens.js stays empty
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
