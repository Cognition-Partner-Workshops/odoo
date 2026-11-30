#!/usr/bin/env python3
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys

import psycopg2

workspace = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(workspace))
from odoo.sql_db import connection_info_for  # noqa: E402
from odoo.tools import config as odoo_config  # noqa: E402


parser = argparse.ArgumentParser(description="Run the shared Odoo Purchase fence against preloaded MongoDB data.")
parser.add_argument("target", choices=("local", "atlas"))
parser.add_argument("action", choices=("init", "status", "reads", "writes", "rollback", "start"))
args = parser.parse_args()
migration = workspace / ".migration"
targetDb = "odoo_booth_po"
profiles = json.loads((migration / "booth_purchase_switch_profiles.json").read_text())
pgDb = profiles[args.target]["postgres_database"]
port = profiles[args.target]["http_port"]
configPath = migration / f"booth_purchase_switch_{args.target}.json"

if args.action == "init":
    config = json.loads((migration / "booth_purchase_switch_template.json").read_text())
    config["postgres_database"] = pgDb
    with configPath.open("x") as file:
        json.dump(config, file, indent=2)
        file.write("\n")
    print(f"{configPath}: source")
    sys.exit(0)

config = json.loads(configPath.read_text())
purchase = config["slices"]["purchase"]
mode = purchase["mode"]
expected = json.loads((migration / "booth_purchase_switch_template.json").read_text())
expected["postgres_database"] = pgDb
expected["slices"]["purchase"]["mode"] = mode
if config != expected or mode not in ("source", "reads", "writes"):
    sys.exit("Unexpected Purchase cutover configuration")
if args.action == "status":
    print(f"{configPath}: {mode}")
    sys.exit(0)

env = os.environ.copy()
if args.target == "atlas":
    env["ODOO_MONGODB_URI"] = env["MONGODB_ATLAS_URI"]
else:
    env.pop("MONGODB_ATLAS_URI", None)
    env["ODOO_MONGODB_URI"] = "mongodb://127.0.0.1:27017"
env.update(
    ODOO_MONGODB_DATABASE=targetDb,
    ODOO_MONGODB_SLICE_CONFIG=str(configPath),
)
if args.target == "atlas":
    env["ODOO_MONGODB_PG_DATABASE"] = pgDb
else:
    env.pop("ODOO_MONGODB_PG_DATABASE", None)
options = [
    "-d", pgDb, "--db-filter", f"^{pgDb}$", "--max-cron-threads=0", "--no-database-list",
]
os.chdir(workspace)
odoo_config.parse_config(options, setup_logging=False)
if not odoo_config["db_port"]:
    options.append("--db_port=5433")
    odoo_config.parse_config(options, setup_logging=False)

if args.action == "start":
    os.execve(sys.executable, [
        sys.executable, "odoo-bin", *options, "--http-interface=127.0.0.1",
        "--http-port", str(port), "--gevent-port", str(port + 2),
    ], env)

fromModes = {"reads": ("source",), "writes": ("reads",), "rollback": ("reads", "writes")}
if mode not in fromModes[args.action]:
    sys.exit(f"Cannot run {args.action} from {mode}")
_, connectionInfo = connection_info_for(pgDb)
with closing(psycopg2.connect(**connectionInfo)) as connection, connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
    sessions, = cursor.fetchone()
    if sessions:
        sys.exit(f"Stop all Odoo and other writers first: {sessions} PostgreSQL sessions for {pgDb}")

fenceCheck = """
from odoo.orm.storage_mongodb import database_name
from odoo.orm.storage_slice import fence

assert database_name() == 'odoo_booth_po'
assert env.registry.storage_slices['purchase.order'] == ('purchase', __MODE__)
mongoModels = {name for name, model in env.registry.models.items() if model._storage == 'mongodb'}
assert mongoModels == (set() if __MODE__ == 'source' else {'purchase.order'}), mongoModels
fence(env, 'purchase', seed=False)
print(f'Purchase fence OK: {env.cr.dbname}, mode={__MODE__}, target={database_name()}, seed=False')
""".replace("__MODE__", repr(mode))
subprocess.run(
    [sys.executable, "odoo-bin", "shell", *options, "--no-http"],
    cwd=workspace, env=env, input=fenceCheck, text=True, check=True,
)
nextMode = "source" if args.action == "rollback" else args.action
purchase["mode"] = nextMode
newConfig = configPath.with_suffix(".new")
newConfig.write_text(json.dumps(config, indent=2) + "\n")
newConfig.replace(configPath)
print(f"Purchase mode {mode} -> {nextMode}; start Odoo to activate it")
