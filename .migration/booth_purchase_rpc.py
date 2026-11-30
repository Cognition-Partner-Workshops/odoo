import argparse
import base64
import hmac
import os
from pathlib import Path

from cryptography.fernet import Fernet
from pymongo import MongoClient
import requests


parser = argparse.ArgumentParser()
parser.add_argument("--verify", type=int)
args = parser.parse_args()
key = hmac.digest(os.environ["ODOO_PG_RO_DSN"].encode(), b"odoo-booth-po-demo-login-v1", "sha256")
credentials = Path(os.environ["ODOO_BOOTH_PO_CREDENTIALS_FILE"]).expanduser()
password = Fernet(base64.urlsafe_b64encode(key)).decrypt(credentials.read_bytes()).decode()

with requests.Session() as session:
    def call(path, params):
        response = session.post(f"http://127.0.0.1:8074{path}", json={
            "jsonrpc": "2.0", "method": "call", "params": params, "id": 1,
        }, timeout=90)
        response.raise_for_status()
        payload = response.json()
        if "error" in payload:
            error = payload["error"]
            raise RuntimeError(error["data"].get("message", error["message"]))
        return payload["result"]

    def modelCall(model, method, args, *, button=False, **kwargs):
        path = "/web/dataset/call_button" if button else f"/web/dataset/call_kw/{model}.{method}"
        return call(path, {"model": model, "method": method, "args": args, "kwargs": kwargs})

    login = call("/web/session/authenticate", {"db": "odoo_booth_po", "login": "demo_po", "password": password})
    assert login["uid"]
    fields = ["name", "state", "order_line", "picking_ids"]
    if args.verify is None:
        atlas = MongoClient(os.environ["MONGODB_ATLAS_URI"])["odoo_booth_po"]["purchaseOrder"]
        existing, = modelCall("purchase.order", "read", [[21]], fields=["partner_id", "order_line"])
        line, = modelCall("purchase.order.line", "read", [existing["order_line"]], fields=["product_id"])
        order = modelCall("purchase.order", "create", [{
            "partner_id": existing["partner_id"][0],
            "order_line": [[0, 0, {"product_id": line["product_id"][0], "product_qty": 2, "price_unit": 12.50}]],
        }])
        print(f"Created Purchase RFQ ID: {order}", flush=True)
        draft, = modelCall("purchase.order", "read", [[order]], fields=fields)
        assert draft["state"] == "draft" and len(draft["order_line"]) == 1
        assert atlas.find_one({"_id": order}, {"state": 1})["state"] == "draft"
        modelCall("purchase.order", "button_confirm", [[order]], button=True)
    else:
        order = args.verify
    confirmed, = modelCall("purchase.order", "read", [[order]], fields=fields)
    assert confirmed["state"] == "purchase" and len(confirmed["picking_ids"]) == 1, confirmed
    print(f"demo_po RPC: {confirmed['name']} (id={order}), {confirmed['state']}; "
          f"{len(confirmed['order_line'])} line, {len(confirmed['picking_ids'])} receipt")

    if args.verify is None:
        doc = atlas.find_one({"_id": order}, {"state": 1, "name": 1, "stockPickingRel": 1})
        assert doc["name"] == confirmed["name"] and doc["state"] == "purchase"
        assert [item["stockPickingId"] for item in doc["stockPickingRel"]] == confirmed["picking_ids"]
        print(f"Atlas: odoo_booth_po.purchaseOrder/{order}, state=purchase, 1 receipt link")
