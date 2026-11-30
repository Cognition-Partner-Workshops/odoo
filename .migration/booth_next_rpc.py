# ruff: noqa: T201
import argparse
import json
import os
from decimal import Decimal
from pathlib import Path

import requests
from bson.decimal128 import Decimal128
from pymongo import MongoClient

DATABASE = "odoo_booth_next"
URL = "http://127.0.0.1:8080"
LOGIN = "demo_next"
PASSWORD_FILE = Path.home() / ".config" / "odoo-booth-next" / "demo_next.password"
MODE_FILE = Path(__file__).resolve().with_name("booth_next_switch_atlas.json")


class Odoo:
    def __init__(self, session):
        self.session = session

    def call(self, path, params):
        response = self.session.post(URL + path, json={
            "jsonrpc": "2.0", "method": "call", "params": params, "id": 1,
        }, timeout=90)
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            error = payload["error"]
            raise RuntimeError(error["data"].get("message", error["message"]))
        return payload["result"]

    def model(self, model, method, args, *, button=False, **kwargs):
        path = "/web/dataset/call_button" if button else f"/web/dataset/call_kw/{model}.{method}"
        return self.call(path, {"model": model, "method": method, "args": args, "kwargs": kwargs})

    def one(self, model, domain, fields, *, order="id"):
        rows = self.model(model, "search_read", [domain], fields=fields, limit=1, order=order)
        if not rows:
            raise RuntimeError(f"No {model} record matches {domain}")
        return rows[0]


def inventory(odoo, atlas):
    outgoingTypes = odoo.model("stock.picking.type", "search", [[["code", "=", "outgoing"]]])
    picking = odoo.one("stock.picking", [
        ["state", "=", "assigned"], ["picking_type_id", "in", outgoingTypes],
    ], ["name", "state"], order="id desc")
    pickingId = picking["id"]
    if atlas is None:
        print(f"{LOGIN} PostgreSQL inventory read: {picking['name']} (id={pickingId}), {picking['state']}")
        return

    result = odoo.model("stock.picking", "button_validate", [[pickingId]], button=True, context={"skip_sms": True})
    for wizardModel, method in (
        ("stock.immediate.transfer", "process"),
        ("stock.backorder.confirmation", "process"),
    ):
        if not isinstance(result, dict) or result.get("res_model") != wizardModel:
            continue
        context = {"button_validate_picking_ids": [pickingId], **(result.get("context") or {}), "skip_sms": True}
        wizardId = result.get("res_id") or odoo.model(
            wizardModel, "create", [{"pick_ids": [[6, 0, [pickingId]]]}], context=context,
        )
        result = odoo.model(wizardModel, method, [[wizardId]], button=True, context=context)

    validated, = odoo.model("stock.picking", "read", [[pickingId]], fields=["name", "state"])
    document = atlas["stockPicking"].find_one({"_id": pickingId}, {"name": 1, "state": 1})
    assert validated["state"] == "done", (validated, result)
    assert document and document["state"] == "done" and document["name"] == validated["name"], document
    print(f"{LOGIN} RPC: {validated['name']} (id={pickingId}), assigned -> done")
    print(f"Atlas: {DATABASE}.stockPicking/{pickingId}, state=done")


def pricelists(odoo, atlas):
    pricelist = odoo.one("product.pricelist", [["name", "=", "Booth Volume Pricing"]], ["name"])
    product = odoo.one("product.product", [["default_code", "=", "FURN_7777"]], ["product_tmpl_id"])
    rule = odoo.one("product.pricelist.item", [
        ["pricelist_id", "=", pricelist["id"]],
        ["product_tmpl_id", "=", product["product_tmpl_id"][0]],
        ["compute_price", "=", "fixed"], ["min_quantity", "=", 1],
    ], ["fixed_price"])
    ruleId = rule["id"]
    if atlas is None:
        print(f"{LOGIN} PostgreSQL pricelist read: {pricelist['name']}, rule {ruleId} at {rule['fixed_price']:.2f}")
        return

    oldPrice = Decimal(str(rule["fixed_price"]))
    newPrice = oldPrice + 1
    updated = odoo.model("product.pricelist.item", "write", [[ruleId], {"fixed_price": float(newPrice)}])
    document = atlas["productPricelistItem"].find_one({"_id": ruleId}, {"fixedPrice": 1})
    fixedPrice = document and document["fixedPrice"]
    assert updated and isinstance(fixedPrice, Decimal128) and fixedPrice.to_decimal() == newPrice, document
    print(f"Atlas: {DATABASE}.productPricelistItem/{ruleId}, fixedPrice={oldPrice:.2f} -> {newPrice:.2f}")

    customer = odoo.one("res.partner", [["customer_rank", ">", 0]], ["name"])
    orderId = odoo.model("sale.order", "create", [{
        "partner_id": customer["id"],
        "pricelist_id": pricelist["id"],
        "order_line": [[0, 0, {"product_id": product["id"], "product_uom_qty": 1}]],
    }])
    order, = odoo.model("sale.order", "read", [[orderId]], fields=["name", "state", "pricelist_id", "order_line"])
    line, = odoo.model("sale.order.line", "read", [order["order_line"]], fields=["price_unit"])
    assert order["state"] == "draft" and order["pricelist_id"][0] == pricelist["id"], order
    assert Decimal(str(line["price_unit"])) == newPrice, line
    print(f"{LOGIN} RPC: quotation {order['name']} (id={orderId}), quantity 1 at {line['price_unit']:.2f}")


def main():
    checks = {"inventory": inventory, "pricelists": pricelists}
    parser = argparse.ArgumentParser(description="Exercise the Atlas booth slices over Odoo JSON-RPC.")
    parser.add_argument("slice", choices=checks)
    parser.add_argument("--source", action="store_true", help="Read through Odoo only, without touching Atlas or demo records.")
    args = parser.parse_args()
    try:
        mode = json.loads(MODE_FILE.read_text())["slices"][args.slice]["mode"]
    except (OSError, ValueError, KeyError, TypeError):
        parser.error(f"Cannot read the mode for {args.slice} from {MODE_FILE}")
    allowedModes = ("source",) if args.source else ("reads", "writes")
    if mode not in allowedModes:
        parser.error(f"{args.slice} is in {mode} mode; this check requires {' or '.join(allowedModes)}")

    with requests.Session() as session:
        odoo = Odoo(session)
        login = odoo.call("/web/session/authenticate", {
            "db": DATABASE, "login": LOGIN, "password": PASSWORD_FILE.read_text().strip(),
        })
        assert login["uid"] and not login["is_admin"], "The booth check requires the non-admin demo operator"
        if args.source:
            checks[args.slice](odoo, None)
        else:
            with MongoClient(os.environ["MONGODB_ATLAS_URI"], serverSelectionTimeoutMS=10000) as client:
                checks[args.slice](odoo, client[DATABASE])


if __name__ == "__main__":
    main()
