# Part of Odoo. See LICENSE file for full copyright and licensing details.
"""Cold-start storage routing for a fenced PostgreSQL clone."""

import json
import logging
import os
from collections import defaultdict
from decimal import localcontext
from pathlib import Path

from odoo.tools import SQL, sql

_logger = logging.getLogger(__name__)


def _canonical_document(document):
    from bson.decimal128 import Decimal128, create_decimal128_context  # noqa: PLC0415

    def normalize(value):
        if isinstance(value, Decimal128):
            with localcontext(create_decimal128_context()):
                return Decimal128(value.to_decimal().normalize())
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value

    return normalize(document)


def load_slices(db_name):
    path = os.environ.get('ODOO_MONGODB_SLICE_CONFIG')
    if not path:
        return {}
    config = json.loads(Path(path).read_text(encoding='utf-8'))
    if config['postgres_database'] != db_name:
        return {}
    models = {}
    for name, entry in config['slices'].items():
        mode = entry['mode']
        if mode not in ('source', 'reads', 'writes'):
            raise ValueError(f"Invalid storage mode {mode!r} for slice {name!r}")
        members = entry['models']
        if not isinstance(members, list) or not members:
            raise ValueError(f"Storage slice {name!r} needs a nonempty model list")
        for model in members:
            if not isinstance(model, str) or not model or model in models:
                raise ValueError(f"Invalid or duplicate storage slice model {model!r}")
            models[model] = (name, mode)
        _logger.info("Storage slice %s: mode=%s reads=%s writes=%s", name, mode,
                     'postgres' if mode == 'source' else 'mongodb',
                     'mongodb' if mode == 'writes' else 'postgres')
    return models


def external_mongo_relation(registry, field):
    """A MongoDB relation already maintained outside the field owner's slice."""
    owner = registry.storage_slices.get(field.model_name, (None, None))[0]
    comodel_slice = registry.storage_slices.get(field.comodel_name, (None, None))[0]
    return owner != comodel_slice and registry[field.comodel_name]._storage == 'mongodb'


def _junction_stays_in_mongodb(env, field, members):
    from . import storage_mongodb as mongo  # noqa: PLC0415

    return (
        field.comodel_name not in members
        and env[field.comodel_name]._storage == 'mongodb'
        and mongo.relation_layout(field, env) is not None
    )


def fence(env, name, *, seed=False):
    """Check a stopped clone, optionally reseeding its allowlisted MongoDB target from source."""
    from . import storage_mongodb as mongo  # noqa: PLC0415

    database = mongo.get_database()
    members = {model: mode for model, (slice_name, mode) in env.registry.storage_slices.items() if slice_name == name}
    if not members:
        raise ValueError(f'Unknown storage slice {name!r}')
    if seed and set(members.values()) != {'source'}:
        raise ValueError('Reseed is only allowed in source mode')
    models = {env[model]._table: env[model] for model in members}
    installed_tables = {model._table for model in env.registry.models.values()}
    for child, (owner, _) in mongo._spec_children().items():
        root = owner['root_table']
        if (child in models) != (root in models and child in installed_tables):
            raise ValueError(f'Storage slice {name!r} must include {root!r} and its embedded table {child!r} together')
    layouts = {table: mongo._layout(model) for table, model in models.items()}
    relations = mongo._spec_relations()
    root_collections = {layout['collection'] for layout in layouts.values() if 'embed' not in layout}
    relation_tables = set()
    external_embeds = set()
    for model in models.values():
        for field in model._fields.values():
            if not (field.store and field.type == 'many2many' and field.relation in relations):
                continue
            spec, embed = relations[field.relation]
            external = external_mongo_relation(env.registry, field)
            if embed is not None and spec['collection'] not in root_collections:
                if not external or field.relation in mongo._mirrored_relations(env.registry):
                    external_embeds.add(field.relation)
                continue
            if embed is None and _junction_stays_in_mongodb(env, field, members):
                continue
            if not external or sql.table_exists(env.cr, field.relation):
                relation_tables.add(field.relation)
    if external_embeds and (missing := external_embeds.difference(sql.existing_tables(env.cr, external_embeds))):
        raise ValueError(
            f'Storage slice {name!r} is missing PostgreSQL relation tables: {", ".join(sorted(missing))}. '
            'Prepare the PostgreSQL shadow schema before switching modes.'
        )
    tables = set(models) | relation_tables
    env.cr.execute(SQL('LOCK TABLE %s IN SHARE MODE', SQL(', ').join(SQL.identifier(table) for table in sorted(tables))))

    def rows(table, columns):
        env.cr.execute(SQL('SELECT %s FROM %s', SQL(', ').join(map(SQL.identifier, columns)), SQL.identifier(table)))
        return env.cr.fetchall()

    roots = {}
    for table, model in models.items():
        if 'embed' in layouts[table]:
            continue
        columns = [field for field in layouts[table]['paths'] if field != 'id']
        roots[layouts[table]['collection']] = {
            row_id: mongo._document(model, row_id, dict(zip(columns, values)))
            for row_id, *values in rows(table, ['id', *columns])
        }
    arrays = defaultdict(set)
    for table, layout in layouts.items():
        if not (embed := layout.get('embed')):
            continue
        docs = roots[layout['collection']]
        columns = [field for field in layout['paths'] if field != 'id']
        arrays[layout['collection']].add(embed['array'])
        for row_id, *values in rows(table, ['id', *columns]):
            doc = mongo._document(models[table], row_id, dict(zip(columns, values)))
            docs[doc[embed['parent_path']]].setdefault(embed['array'], []).append(mongo._element(embed, doc))
    junctions = {}
    for table in sorted(relation_tables):
        spec, embed = relations[table]
        name = spec['collection']
        if embed:
            other = embed['child_fields'][0]
            arrays[name].add(embed['array_path'])
            for parent_id, other_id in rows(table, [embed['parent_key'][0], other['source']]):
                roots[name][parent_id].setdefault(embed['array_path'], []).append({other['target']: other_id})
        else:
            source, target = spec['key']['source'], spec['key']['target']
            junctions[name] = [dict(zip(target, values)) for values in rows(table, source)]

    from bson import json_util  # noqa: PLC0415

    def canonical(docs, name, junction):
        result = []
        for doc in docs:
            doc = _canonical_document(doc)
            if junction:
                doc.pop('_id', None)
            for key in arrays[name]:
                if doc.get(key):
                    doc[key] = sorted(doc[key], key=json_util.dumps)
                else:
                    doc.pop(key, None)
            result.append(json_util.dumps(doc, sort_keys=True))
        return sorted(result)

    prefix = mongo.collection_prefix(env.cr.dbname)
    for name, docs in ([(key, list(value.values())) for key, value in roots.items()] + list(junctions.items())):
        collection = database[prefix + name]
        expected = canonical(docs, name, name in junctions)
        if seed:
            collection.delete_many({})
            if docs:
                collection.insert_many(docs)
        if expected != canonical(collection.find(), name, name in junctions):
            raise ValueError(f'Storage slice differs between PostgreSQL and MongoDB: {name}')
        _logger.info('Storage fence %s: %s documents match PostgreSQL', name, len(expected))
