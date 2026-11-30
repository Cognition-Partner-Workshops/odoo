#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
odooPython="$HOME/.venvs/odoo/bin/python"
recon="$HOME/.venvs/recon/bin/recon"
profile="$HOME/repos/mongo-migration-plugin/skills/mongo-migration/profiles/postgresql.md"
targetDb=odoo_booth_po
unit=purchaseOrder
export ODOO_MONGODB_DATABASE="$targetDb"

case "$#" in
    0) ;;
    2)
        [[ "$1" == --apply && "$2" == mongo-run/* ]] || exit 2
        git fetch origin "refs/heads/$2"
        git show FETCH_HEAD:.migration/allowed_targets.json | "$odooPython" -c '
import json, sys
if "odoo_booth_po" not in json.load(sys.stdin)["databases"]:
    sys.exit("Refusing Atlas write: the approved base must allow odoo_booth_po")
'
        : "${MONGODB_ATLAS_URI:?Atlas secret is required for --apply}"
        : "${RECON_REDACT_SALT:?Set the engagement-wide recon redaction salt for --apply}"
        ;;
    *) echo "Usage: bash .migration/load/booth_purchase.sh [--apply <approved mongo-run base>]" >&2; exit 2 ;;
esac

ODOO_BOOTH_PO_PG_RO_DSN=$("$odooPython" - <<'PY'
import json
import os
from urllib.parse import unquote, urlsplit

dsn = os.environ["ODOO_PG_RO_DSN"]
password = json.loads(dsn)["password"] if dsn.lstrip().startswith("{") else unquote(urlsplit(dsn).password or "")
if not password:
    raise SystemExit("ODOO_PG_RO_DSN carries no password")
print(json.dumps(dict(database="odoo_booth_po", user="odoo_booth_po_ro",
                      host="127.0.0.1", port=5433, password=password)))
PY
)
export ODOO_BOOTH_PO_PG_RO_DSN

if [[ $# == 0 ]]; then
    env -u MONGODB_ATLAS_URI "$odooPython" - <<'PY'
import runpy
from contextlib import closing

loader = runpy.run_path(".migration/load/load_unit.py")
assert loader["TARGET_DB"] == "odoo_booth_po"
spec, = loader["unit_specs"](loader["unit_entry"]("purchaseOrder"))
connection, _ = loader["connect_source"]("ODOO_BOOTH_PO_PG_RO_DSN", None)
with closing(connection), connection.cursor() as cursor:
    docs = loader["documents"](cursor, spec)
loader["validate"](spec, docs)
print(f"Dry run: {len(docs)} purchaseOrder documents validated from PostgreSQL; Atlas not contacted")
PY
    exit
fi

evidence="$HOME/odoo-booth-po-evidence"
mkdir -p "$evidence"
"$odooPython" .migration/load/load_unit.py --unit "$unit" \
    --source-dsn-secret ODOO_BOOTH_PO_PG_RO_DSN --report "$evidence/load.json"
"$recon" run --unit "$unit" --family postgresql --mode live \
    --mapping .migration/mapping_spec.json --collections "$unit" \
    --tolerances .migration/recon_tolerances.json --canonicalization "$profile" \
    --ops ".migration/recon/$unit/ops.json" --source-dsn-secret ODOO_BOOTH_PO_PG_RO_DSN \
    --target-uri-secret MONGODB_ATLAS_URI --target-db "$targetDb" \
    --allowed-targets-file .migration/allowed_targets.json --out "$evidence/recon"
