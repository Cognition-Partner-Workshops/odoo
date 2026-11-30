#!/usr/bin/env python3
# ruff: noqa: T201
import argparse
import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import psycopg2

workspace = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(workspace))
from odoo.sql_db import connection_info_for  # noqa: E402
from odoo.tools import config as odoo_config  # noqa: E402

parser = argparse.ArgumentParser(description="Run a fenced cutover for the Inventory and Pricelists Atlas booth slices.")
parser.add_argument("command", choices=("init", "status", "start", "inventory", "pricelists"))
fromModes = {
    "seed": ("source",),
    "reads": ("source",),
    "writes": ("reads",),
    "rollback": ("reads", "writes"),
}
parser.add_argument("action", nargs="?", choices=fromModes)
args = parser.parse_args()
sliceNames = ("inventory", "pricelists")
if (args.command in sliceNames) != (args.action is not None):
    parser.error("Specify a cutover action only after inventory or pricelists")

migration = workspace / ".migration"
targetDb = "odoo_booth_next"
configPath = migration / "booth_next_switch_atlas.json"
expected = json.loads((migration / "booth_next_switch_template.json").read_text())
if expected["postgres_database"] != targetDb:
    sys.exit("Unexpected PostgreSQL database in the booth template")
if args.command == "init":
    with configPath.open("x") as file:
        json.dump(expected, file, indent=2)
        file.write("\n")
    print(f"{configPath}: both slices in source")
    sys.exit(0)

config = json.loads(configPath.read_text())
for name in sliceNames:
    mode = config.get("slices", {}).get(name, {}).get("mode")
    if mode not in ("source", "reads", "writes"):
        sys.exit(f"Invalid mode for {name}: {mode!r}")
    expected["slices"][name]["mode"] = mode
if config != expected:
    sys.exit("Unexpected Inventory/Pricelists cutover configuration")
if args.command == "status":
    for name, entry in config["slices"].items():
        print(f"{name}: {entry['mode']}")
    sys.exit(0)

env = os.environ | {
    "ODOO_MONGODB_URI": os.environ["MONGODB_ATLAS_URI"],
    "ODOO_MONGODB_DATABASE": targetDb,
    "ODOO_MONGODB_PG_DATABASE": targetDb,
    "ODOO_MONGODB_SLICE_CONFIG": str(configPath),
}
options = [
    "-d", targetDb, "--db_port=5433", "--db-filter", f"^{targetDb}$",
    "--max-cron-threads=0", "--no-database-list",
]
os.chdir(workspace)
if args.command == "start":
    os.execve(sys.executable, [
        sys.executable, "odoo-bin", *options, "--http-interface=127.0.0.1",
        "--http-port=8080", "--gevent-port=8082",
    ], env)

sliceName = args.command
mode = config["slices"][sliceName]["mode"]
if mode not in fromModes[args.action]:
    sys.exit(f"Cannot run {args.action} on {sliceName} from {mode}")
odoo_config.parse_config(options, setup_logging=False)
_, connectionInfo = connection_info_for(targetDb)
with closing(psycopg2.connect(**connectionInfo)) as connection, connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
    sessions, = cursor.fetchone()
    if sessions:
        sys.exit(f"Stop all Odoo and other writers first: {sessions} PostgreSQL sessions for {targetDb}")

mongoModels = sorted(
    model for entry in config["slices"].values() if entry["mode"] in ("reads", "writes")
    for model in entry["models"]
)
expectedSlices = {
    model: (name, entry["mode"])
    for name, entry in config["slices"].items()
    for model in entry["models"]
}
seed = args.action == "seed"
fenceCheck = f"""
from odoo.orm.storage_mongodb import database_name
from odoo.orm.storage_slice import fence

assert env.cr.dbname == 'odoo_booth_next'
assert database_name() == 'odoo_booth_next'
assert env.registry.storage_slices == {expectedSlices!r}
mongoModels = {{name for name, model in env.registry.models.items() if model._storage == 'mongodb'}}
assert mongoModels == set({mongoModels!r}), mongoModels
fence(env, {sliceName!r}, seed={seed!r})
print('Booth fence OK: {sliceName}, mode={mode}, target=odoo_booth_next, seed={seed}')
"""
subprocess.run(
    [sys.executable, "odoo-bin", "shell", *options, "--no-http"],
    cwd=workspace, env=env, input=fenceCheck, text=True, check=True,
)
if not seed:
    nextMode = "source" if args.action == "rollback" else args.action
    config["slices"][sliceName]["mode"] = nextMode
    newConfig = configPath.with_suffix(".new")
    newConfig.write_text(json.dumps(config, indent=2) + "\n")
    newConfig.replace(configPath)
    print(f"{sliceName}: {mode} -> {nextMode}; start Odoo to activate it")
