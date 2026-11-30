# Odoo

[![Build Status](https://runbot.odoo.com/runbot/badge/flat/1/master.svg)](https://runbot.odoo.com/runbot)
[![Tech Doc](https://img.shields.io/badge/master-docs-875A7B.svg?style=flat&colorA=8F8F8F)](https://www.odoo.com/documentation/master)
[![Help](https://img.shields.io/badge/master-help-875A7B.svg?style=flat&colorA=8F8F8F)](https://www.odoo.com/forum/help-1)
[![Nightly Builds](https://img.shields.io/badge/master-nightly-875A7B.svg?style=flat&colorA=8F8F8F)](https://nightly.odoo.com/)

Odoo is a suite of web based open source business apps.

The main Odoo Apps include an [Open Source CRM](https://www.odoo.com/page/crm),
[Website Builder](https://www.odoo.com/app/website),
[eCommerce](https://www.odoo.com/app/ecommerce),
[Warehouse Management](https://www.odoo.com/app/inventory),
[Project Management](https://www.odoo.com/app/project),
[Billing &amp; Accounting](https://www.odoo.com/app/accounting),
[Point of Sale](https://www.odoo.com/app/point-of-sale-shop),
[Human Resources](https://www.odoo.com/app/employees),
[Marketing](https://www.odoo.com/app/social-marketing),
[Manufacturing](https://www.odoo.com/app/manufacturing),
[...](https://www.odoo.com/)

Odoo Apps can be used as stand-alone applications, but they also integrate seamlessly so you get
a full-featured [Open Source ERP](https://www.odoo.com) when you install several Apps.

## Getting started with Odoo

For a standard installation please follow the [Setup instructions](https://www.odoo.com/documentation/master/administration/install/install.html)
from the documentation.

To learn the software, we recommend the [Odoo eLearning](https://www.odoo.com/slides),
or [Scale-up, the business game](https://www.odoo.com/page/scale-up-business-game).
Developers can start with [the developer tutorials](https://www.odoo.com/documentation/master/developer/howtos.html).

## Purchase MongoDB booth demo

The demo switches only purchase-order headers. Order lines, receipts, and vendor
bills stay on PostgreSQL. Use the booth Odoo virtualenv, a preloaded
`odoo_booth_po` PostgreSQL clone (port 5433) and Atlas database, and the
provisioned `MONGODB_ATLAS_URI`. See the [shared cutover guide](doc/mongodb-booth-cutover.md)
for how the fence and modes work.

From the repository root:

```bash
FLIP=.migration/booth_purchase_flip.py
python "$FLIP" atlas init      # Once per checkout: create a local source-mode config
python "$FLIP" atlas status
python "$FLIP" atlas reads     # source → reads
python "$FLIP" atlas writes    # reads → writes
python "$FLIP" atlas rollback  # reads or writes → source
```

Stop Odoo and every other writer before **each** transition. The runner checks
parity without reseeding and leaves the mode unchanged if the fence fails.
After each successful transition, run `python "$FLIP" atlas start` in a
background shell. Open [Odoo on port 8074](http://127.0.0.1:8074/web/login);
the startup log shows which stores serve reads and writes. For a local dry run,
use `local` instead of `atlas`, with the separately preloaded
`odoo_booth_po_cutover_test` clone and local MongoDB on port 27017 (Odoo port 8075).

With Atlas writes active, `python .migration/booth_purchase_rpc.py` creates and
confirms an RFQ as `demo_po` and checks the Atlas document. Use `--verify ORDER_ID`
to read an existing order without creating another. Set
`ODOO_BOOTH_PO_CREDENTIALS_FILE` to the provisioned local encrypted login file
and provide `ODOO_PG_RO_DSN` through the environment. Run live reconciliation
without reloading data with `python .migration/booth_purchase_recon.py EVIDENCE_DIR`
(requires the booth recon environment and migration plugin checkout). Keep the
login file, generated mode files, and evidence out of Git.

## Security

If you believe you have found a security issue, check our [Responsible Disclosure page](https://www.odoo.com/security-report)
for details and get in touch with us via email.
