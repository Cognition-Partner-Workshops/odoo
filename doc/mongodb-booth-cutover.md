# Local Odoo booth cutover

Set `ODOO_MONGODB_SLICE_CONFIG` to the path of a JSON file. For example:

```json
{
  "postgres_database": "odoo_booth",
  "slices": {
    "sales": {"models": ["sale.order", "sale.order.line"], "mode": "source"},
    "purchase": {"models": ["purchase.order"], "mode": "source"}
  }
}
```

The registry loads the modes at startup. Its `Storage slice` log lines show
each slice's mode, read store and authoritative write store. Unlisted models
keep their existing storage configuration. `reads` serves MongoDB reads and
writes PostgreSQL first, with synchronous MongoDB updates in the same Odoo
operation. `writes` serves and updates MongoDB and keeps a complete PostgreSQL
copy for rollback. PostgreSQL still allocates IDs and coordinates ORM rollback.

This procedure is for a small PostgreSQL clone with Odoo as the sole writer.
MongoDB can be local or remote: set `ODOO_MONGODB_URI` by secret reference
for a remote server and select a database from the committed allowlist with
`ODOO_MONGODB_DATABASE` (defaults to the first entry). Leave
`ODOO_MONGODB_PG_DATABASE` unset to keep the clone's MongoDB collections
namespaced. Seeding replaces the contents of the slice's target collections.
Stop the server and every other writer before each step. With the old config still
active, start `odoo-bin shell --no-http -d odoo_booth --db_port=5433` and run:

```python
from odoo.orm.storage_slice import fence
fence(env, 'sales', seed=True)  # only for source -> reads
```

For `reads` → `writes` or rollback from either mode to `source`, run the same
check without `seed=True`. Do not flip if it reports a difference. Exit the
shell, change only that slice's mode, and restart the server. Its startup log
is the record of the active mode. Do not allow other writers between the check
and restart. This does not supply production CDC, a production writer fence,
or recovery from a process failure between the two database commits.
