import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import unquote, urlsplit


home = Path.home()
dsn = os.environ["ODOO_PG_RO_DSN"]
password = json.loads(dsn)["password"] if dsn.lstrip().startswith("{") else unquote(urlsplit(dsn).password or "")
if not password:
    sys.exit("ODOO_PG_RO_DSN carries no password")
env = dict(os.environ, ODOO_BOOTH_PO_PG_RO_DSN=json.dumps({
    "database": "odoo_booth_po", "user": "odoo_booth_po_ro", "host": "127.0.0.1", "port": 5433, "password": password,
}))
env.setdefault("RECON_REDACT_SALT", hashlib.sha256(b"booth-purchase-recon-v1\0" + password.encode()).hexdigest())
subprocess.run([
    str(home / ".venvs/recon/bin/recon"), "run", "--unit", "purchaseOrder", "--family", "postgresql",
    "--mode", "live", "--mapping", ".migration/mapping_spec.json", "--collections", "purchaseOrder",
    "--tolerances", ".migration/recon_tolerances.json",
    "--canonicalization", str(home / "repos/mongo-migration-plugin/skills/mongo-migration/profiles/postgresql.md"),
    "--ops", ".migration/recon/purchaseOrder/ops.json", "--source-dsn-secret", "ODOO_BOOTH_PO_PG_RO_DSN",
    "--target-uri-secret", "MONGODB_ATLAS_URI", "--target-db", "odoo_booth_po",
    "--allowed-targets-file", ".migration/allowed_targets.json", "--out", sys.argv[1],
], cwd=Path(__file__).resolve().parent.parent, env=env, check=True)
