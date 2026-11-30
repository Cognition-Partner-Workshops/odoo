import datetime as dt
import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psycopg2.errors
import pymongo.collection
import pymongo.errors
from bson.decimal128 import Decimal128

from odoo import Command, models
from odoo.exceptions import UserError
from odoo.fields import Domain
from odoo.orm import storage_mongodb, storage_slice
from odoo.tests import TransactionCase, tagged
from odoo.tools import SQL, mute_logger, sql
from odoo.tools.translate import TranslationImporter


def setUpModule():
    host = storage_mongodb.get_database().client.address[0]
    if host not in ('localhost', '127.0.0.1'):
        raise unittest.SkipTest(f"MongoDB storage tests run against a local server only, not {host}")


@tagged('at_install', '-post_install')
class TestStorageMongodb(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Incoterm = cls.env['test_orm_mongodb.incoterm']
        cls.Lock = cls.env['test_orm_mongodb.lock_exception']
        cls.Category = cls.env['test_orm_mongodb.storage_category']
        cls.Capacity = cls.env['test_orm_mongodb.storage_capacity']
        cls.Expression = cls.env['test_orm_mongodb.report_expression']
        cls.company = cls.env.company

    def doc(self, record):
        return storage_mongodb.get_collection(record).find_one({'_id': record.id})

    # -- documents and shadow table ------------------------------------------

    def test_database_override_must_match_allowlist(self):
        database = storage_mongodb.get_database().name
        with patch.dict(os.environ, {'ODOO_MONGODB_DATABASE': database}):
            self.assertEqual(storage_mongodb.get_database().name, database)
        with patch.dict(os.environ, {'ODOO_MONGODB_DATABASE': database + '_other'}):
            with self.assertRaisesRegex(storage_mongodb.StorageError, 'is not allowed'):
                storage_mongodb.get_database()

    def test_database_selection_preserves_the_first_allowlisted_default(self):
        with patch.dict(os.environ):
            os.environ.pop('ODOO_MONGODB_DATABASE', None)
            self.assertEqual(storage_mongodb.get_database().name, 'odoo_booth')
            os.environ['ODOO_MONGODB_DATABASE'] = 'odoo_booth_po'
            self.assertEqual(storage_mongodb.get_database().name, 'odoo_booth_po')

    def test_cold_slice_config_is_database_scoped_and_disjoint(self):
        slices = {
            'sales': {'models': ['sale.order', 'sale.order.line'], 'mode': 'reads'},
            'purchase': {'models': ['purchase.order'], 'mode': 'writes'},
        }
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / 'slices.json'
            with patch.dict(os.environ, {'ODOO_MONGODB_SLICE_CONFIG': str(config)}):
                config.write_text(json.dumps({'postgres_database': 'booth', 'slices': slices}))
                self.assertEqual(storage_slice.load_slices('other'), {})
                self.assertEqual(storage_slice.load_slices('booth'), {
                    'sale.order': ('sales', 'reads'), 'sale.order.line': ('sales', 'reads'),
                    'purchase.order': ('purchase', 'writes'),
                })
                slices['purchase']['models'].append('sale.order.line')
                config.write_text(json.dumps({'postgres_database': 'booth', 'slices': slices}))
                with self.assertRaisesRegex(ValueError, 'duplicate storage slice model'):
                    storage_slice.load_slices('booth')

    def test_slice_fence_compares_decimal_values_not_scales(self):
        def document(quantity):
            return {'line': [{'id': 1, 'quantity': Decimal128(quantity)}]}

        canonical = storage_slice._canonical_document
        self.assertEqual(canonical(document('11.00')), canonical(document('11.0')))
        self.assertNotEqual(canonical(document('11.00')), canonical(document('11.01')))

    def test_fence_accepts_remote_uri_only_for_allowlisted_database(self):
        uri = 'mongodb://booth.example.invalid:27017'
        with (
            patch.dict(os.environ, {'ODOO_MONGODB_URI': uri}),
            patch.object(storage_mongodb, '_client') as client,
        ):
            with patch.dict(os.environ, {'ODOO_MONGODB_DATABASE': 'odoo_booth_po'}):
                with self.assertRaisesRegex(ValueError, 'Unknown storage slice'):
                    storage_slice.fence(self.env, 'unknown')
                client.assert_called_once_with(uri)
                client.return_value.get_database.assert_called_once_with('odoo_booth_po')
            client.reset_mock()
            with patch.dict(os.environ, {'ODOO_MONGODB_DATABASE': 'not_allowlisted'}):
                with self.assertRaisesRegex(storage_mongodb.StorageError, 'is not allowed'):
                    storage_slice.fence(self.env, 'unknown', seed=True)
                client.assert_not_called()

    def test_fence_reconciles_only_embedded_relations_owned_by_slice(self):
        model = SimpleNamespace(
            _table='purchase_order',
            _fields={
                name: SimpleNamespace(
                    store=True, type='many2many', relation=table,
                    model_name='purchase.order', comodel_name=comodel,
                )
                for name, table, comodel in (
                    ('invoice_ids', 'account_move_purchase_order_rel', 'account.move'),
                    ('picking_ids', 'purchase_order_stock_picking_rel', 'stock.picking'),
                )
            },
        )
        env = MagicMock()
        env.registry.storage_slices = {'purchase.order': ('purchase', 'reads')}
        env.__getitem__.return_value = model
        env.cr.dbname = self.env.cr.dbname
        env.cr.fetchall.side_effect = [[(42,)], [(42, 9)]]
        layout = {'collection': 'purchaseOrder', 'paths': {'id': '_id'}}
        collection = MagicMock()
        collection.find.return_value = [{'_id': 42, 'stockPickingRel': [{'stockPickingId': 9}]}]
        target = {storage_mongodb.collection_prefix(env.cr.dbname) + 'purchaseOrder': collection}

        with (
            patch.object(storage_mongodb, '_layout', return_value=layout),
            patch.object(storage_mongodb, 'get_database', return_value=target),
            patch.object(sql, 'existing_tables', return_value=['account_move_purchase_order_rel']),
        ):
            storage_slice.fence(env, 'purchase')
            queries = [str(call.args[0]) for call in env.cr.execute.call_args_list]
            self.assertNotIn('account_move_purchase_order_rel', ' '.join(queries))
            self.assertIn('purchase_order_stock_picking_rel', queries[0])
            self.assertIn('purchase_order_stock_picking_rel', queries[-1])
            collection.find.return_value = [{'_id': 42}]
            env.cr.fetchall.side_effect = [[(42,)], [(42, 9)]]
            with self.assertRaisesRegex(ValueError, 'differs between PostgreSQL and MongoDB: purchaseOrder'):
                storage_slice.fence(env, 'purchase')

    def test_fence_preserves_junction_already_served_by_mongodb(self):
        field = SimpleNamespace(
            store=True, type='many2many', relation='sale_order_line_stock_route_rel',
            model_name='sale.order.line', comodel_name='stock.route',
            column1='sale_order_line_id', column2='stock_route_id',
        )
        line = SimpleNamespace(
            _table='sale_order_line', _storage=None, _fields={'route_ids': field},
            _storage_slice_mode='source', _shadow_relations=(),
        )
        route = SimpleNamespace(
            _table='stock_route', _storage='mongodb', _fields={},
            _storage_slice_mode=None, _shadow_relations=(),
        )
        models = {'sale.order.line': line, 'stock.route': route}
        env = MagicMock()
        env.registry.models = models
        env.registry.storage_slices = {'sale.order.line': ('sales', 'source')}
        env.registry.ready = False
        env.registry.__getitem__.side_effect = models.__getitem__
        env.__getitem__.side_effect = models.__getitem__
        env.cr.dbname = self.env.cr.dbname
        env.cr.fetchall.side_effect = [[], [(42, 8)]]
        layout = {'collection': 'saleOrderLine', 'paths': {'id': '_id'}}
        root = MagicMock()
        root.find.return_value = []
        junction = MagicMock()
        junction.find.return_value = [{'saleOrderLineId': 42, 'stockRouteId': 9}]
        prefix = storage_mongodb.collection_prefix(env.cr.dbname)
        target = {prefix + 'saleOrderLine': root, prefix + 'saleOrderLineStockRouteRel': junction}

        self.assertEqual(storage_mongodb.relation_layout(field, env)['collection'], 'saleOrderLineStockRouteRel')
        with (
            patch.object(storage_mongodb, '_layout', return_value=layout),
            patch.object(storage_mongodb, '_spec_children', return_value={}),
            patch.object(storage_mongodb, 'get_database', return_value=target),
            patch.object(sql, 'existing_tables', return_value=[]) as existing_tables,
        ):
            line._shadow_relations = ('route_ids',)
            with self.assertRaisesRegex(ValueError, f'missing PostgreSQL relation tables: {field.relation}'):
                storage_slice.fence(env, 'sales', seed=True)
            env.cr.execute.assert_not_called()
            root.delete_many.assert_not_called()
            existing_tables.return_value = [field.relation]
            storage_slice.fence(env, 'sales', seed=True)
            line._shadow_relations = ()
            existing_tables.return_value = []
            env.cr.fetchall.side_effect = [[], [(42, 8)]]
            storage_slice.fence(env, 'sales')
        self.assertEqual(junction.mock_calls, [])
        self.assertNotIn(field.relation, ' '.join(str(call.args[0]) for call in env.cr.execute.call_args_list))

    def test_fence_rejects_missing_external_relation_mirror(self):
        relation = 'stock_reference_purchase_rel'
        purchase = SimpleNamespace(
            _table='purchase_order',
            _storage_slice_mode='source',
            _shadow_relations=(),
            _fields={'reference_ids': SimpleNamespace(
                store=True, type='many2many', relation=relation,
                model_name='purchase.order', comodel_name='stock.reference',
            )},
        )
        stock = SimpleNamespace(
            _table='stock_reference', _storage='mongodb', _storage_slice_mode=None,
            _fields={}, _shadow_relations=(),
        )
        models = {'purchase.order': purchase, 'stock.reference': stock}
        env = MagicMock()
        env.registry.models = models
        env.registry.storage_slices = {'purchase.order': ('purchase', 'source')}
        env.registry.__getitem__.side_effect = models.__getitem__
        env.__getitem__.side_effect = models.__getitem__
        env.cr.dbname = self.env.cr.dbname
        env.cr.fetchall.return_value = []
        layout = {'collection': 'purchaseOrder', 'paths': {'id': '_id'}}
        collection = MagicMock()
        collection.find.return_value = []
        target = {storage_mongodb.collection_prefix(env.cr.dbname) + 'purchaseOrder': collection}

        with (
            patch.object(storage_mongodb, '_layout', return_value=layout),
            patch.object(storage_mongodb, 'get_database', return_value=target),
            patch.object(sql, 'existing_tables', return_value=[]),
        ):
            storage_slice.fence(env, 'purchase')
            env.cr.execute.reset_mock()
            purchase._shadow_relations = ('reference_ids',)
            env.registry.__dict__.pop('_mongodb_mirrored_relations', None)
            with self.assertRaisesRegex(ValueError, f'missing PostgreSQL relation tables: {relation}'):
                storage_slice.fence(env, 'purchase', seed=True)
            env.cr.execute.assert_not_called()
            collection.delete_many.assert_not_called()

    def test_fence_rejects_split_embedded_models_before_seeding(self):
        models = {
            'sale.order': SimpleNamespace(_table='sale_order'),
            'sale.order.line': SimpleNamespace(_table='sale_order_line'),
        }
        env = MagicMock()
        env.__getitem__.side_effect = models.__getitem__
        env.registry.models = models
        env.registry.storage_slices = {
            'sale.order': ('orders', 'source'),
            'sale.order.line': ('lines', 'source'),
        }
        with patch.object(storage_mongodb, 'get_database') as database:
            for name in ('orders', 'lines'):
                with self.subTest(slice=name), self.assertRaisesRegex(
                    ValueError, "must include 'sale_order' and its embedded table 'sale_order_line' together",
                ):
                    storage_slice.fence(env, name, seed=True)
            env.cr.execute.assert_not_called()
            database.return_value.__getitem__.assert_not_called()

    def test_create_writes_spec_layout(self):
        lock = self.Lock.create({
            'company_id': self.company.id,
            'reason': 'audit',
            'lock_date': '2026-01-31',
            'end_datetime': dt.datetime(2026, 2, 1, 12, 30, 15, 123456),
        })
        doc = self.doc(lock)
        self.assertEqual(storage_mongodb.get_collection(lock).name, f'{self.env.cr.dbname}__accountLockException')
        self.assertEqual(doc['companyId'], self.company.id)
        self.assertEqual(doc['reason'], 'audit')
        self.assertEqual(doc['lockDate'], dt.datetime(2026, 1, 31))
        self.assertEqual(doc['endDatetime'], dt.datetime(2026, 2, 1, 12, 30, 15, 123000))
        self.assertIs(doc['active'], True)
        self.assertEqual(doc['createUid'], self.env.uid)
        self.assertNotIn('userId', doc, "NULL is stored as a missing key")
        self.assertNotIn('companyLockDate', doc)

        lock.invalidate_recordset()
        self.assertEqual(lock.lock_date, dt.date(2026, 1, 31))
        self.assertEqual(lock.reason, 'audit')
        self.assertFalse(lock.user_id)

    def test_partner_merge_repoints_documents(self):
        # the merge wizard rewrites foreign keys with raw SQL: the documents must follow
        Users = self.env['res.users'].with_context(no_reset_password=True)
        src, dst = Users.create([{'name': 'Src', 'login': 'merge_src'}, {'name': 'Dst', 'login': 'merge_dst'}])
        lock = self.Lock.create({'company_id': self.company.id, 'user_id': src.id})
        self.env['base.partner.merge.automatic.wizard']._update_foreign_keys_generic('res.users', src, dst)
        self.assertEqual(self.doc(lock)['userId'], dst.id)
        self.assertEqual(lock.user_id, dst)

    def test_decimal_and_double(self):
        category = self.Category.create({'name': 'Pallet', 'max_weight': 1250.125})
        capacity = self.Capacity.create({'storage_category_id': category.id, 'quantity': 2.5})
        self.assertIsInstance(self.doc(category)['maxWeight'], Decimal128)
        self.assertEqual(self.doc(category)['maxWeight'].to_decimal(), Decimal('1250.125'))
        self.assertEqual(self.doc(capacity)['quantity'], 2.5)
        self.env.invalidate_all()
        self.assertEqual(category.max_weight, 1250.125)
        self.assertEqual(capacity.quantity, 2.5)
        self.assertEqual(category.capacity_ids, capacity)

    def test_in_falsy_value_matches_unset(self):
        category = self.Category.create({'name': 'Shelf'})
        unset = self.Capacity.create({'storage_category_id': category.id})
        zero = self.Capacity.create({'storage_category_id': category.id, 'quantity': 0})
        some = self.Capacity.create({'storage_category_id': category.id, 'quantity': 2.5})
        domain = [('storage_category_id', '=', category.id)]
        # like PostgreSQL, 0 also matches NULL, whose value reads as 0
        self.assertEqual(self.Capacity.search(domain + [('quantity', 'in', [0])], order='id'), unset + zero)
        self.assertEqual(self.Capacity.search(domain + [('quantity', 'not in', [0])], order='id'), some)
        self.assertEqual(self.Capacity.search(domain + [('quantity', 'in', [0, 2.5])], order='id'), unset + zero + some)

    def test_new_field_gets_default(self):
        # a module adding a field to existing documents fills in its default
        incoterm = self.Incoterm.create({'code': 'FCA', 'name': 'Free Carrier'})
        storage_mongodb.update(self.Incoterm, incoterm.ids, [{'active': None}])
        self.assertNotIn('active', self.doc(incoterm))
        self.assertEqual(storage_mongodb._new_fields(self.Incoterm), [])
        self.patch(storage_mongodb, '_new_fields', lambda model: [model._fields['active']])
        storage_mongodb.auto_init(self.Incoterm)
        self.assertIs(self.doc(incoterm)['active'], True)

    def test_shadow_column_of_unloaded_field_is_nullable(self):
        # a later module's required column must not block creates while it is not loaded
        cr = self.env.cr
        cr.execute("ALTER TABLE account_incoterms ADD COLUMN later_policy varchar NOT NULL DEFAULT 'x'")
        cr.execute("ALTER TABLE account_incoterms ALTER COLUMN later_policy DROP DEFAULT")
        storage_mongodb.auto_init(self.Incoterm)
        cr.execute(SQL(
            "SELECT attnotnull FROM pg_attribute WHERE attrelid = %s::regclass AND attname = %s",
            'account_incoterms', 'later_policy',
        ))
        self.assertIs(cr.fetchone()[0], False)
        incoterm = self.Incoterm.create({'code': 'CPT', 'name': 'Carriage Paid To'})
        self.env.flush_all()
        cr.execute("SELECT later_policy FROM account_incoterms WHERE id = %s", [incoterm.id])
        self.assertIsNone(cr.fetchone()[0])

    def test_group_by_decimal(self):
        categories = self.Category.create([
            {'name': 'Crate', 'max_weight': 2.5},
            {'name': 'Bin', 'max_weight': 2.5},
            {'name': 'Rack', 'max_weight': 7.25},
        ])
        groups = self.Category._read_group([('id', 'in', categories.ids)], ['max_weight'], ['__count'])
        self.assertEqual(groups, [(2.5, 2), (7.25, 1)])

    def test_shadow_table(self):
        cr = self.env.cr
        self.assertEqual(set(sql.table_columns(cr, 'account_lock_exception')), {'id', 'company_id'})
        self.assertEqual(set(sql.table_columns(cr, 'account_incoterms')), {'id'})
        lock = self.Lock.create({'company_id': self.company.id})
        cr.execute("SELECT company_id FROM account_lock_exception WHERE id = %s", [lock.id])
        self.assertEqual(cr.fetchone()[0], self.company.id)

        other = self.env['res.company'].create({'name': 'Other'})
        lock.company_id = other
        lock.reason = 'moved'
        self.env.flush_all()
        cr.execute("SELECT company_id FROM account_lock_exception WHERE id = %s", [lock.id])
        self.assertEqual(cr.fetchone()[0], other.id)
        self.assertEqual(self.doc(lock)['companyId'], other.id)

    def test_layout_follows_model_setup(self):
        # a later module adds fields to the same _fields mapping: the layout must follow
        Category = self.env['test_orm_mongodb.category']
        self.registry._mongodb_layouts[Category._name] = (Category._fields, {'paths': {}})
        self.registry._setup_models__(self.env.cr, [Category._name])
        self.assertIn('name', storage_mongodb._layout(Category)['paths'])

    def test_write_and_unset(self):
        lock = self.Lock.create({'company_id': self.company.id, 'reason': 'a', 'user_id': self.env.uid})
        lock.write({'reason': 'b', 'user_id': False})
        self.env.flush_all()
        doc = self.doc(lock)
        self.assertEqual(doc['reason'], 'b')
        self.assertNotIn('userId', doc)
        self.assertEqual(doc['writeUid'], self.env.uid)

    def test_translations(self):
        self.env['res.lang']._activate_lang('fr_FR')
        incoterm = self.Incoterm.create({'code': 'EXW', 'name': 'Ex Works'})
        incoterm.with_context(lang='fr_FR').name = 'A l\'usine'
        self.env.flush_all()
        self.assertEqual(self.doc(incoterm)['name'], {'en_US': 'Ex Works', 'fr_FR': "A l'usine"})
        incoterm.invalidate_recordset()
        self.assertEqual(incoterm.name, 'Ex Works')
        self.assertEqual(incoterm.with_context(lang='fr_FR').name, "A l'usine")
        Incoterm_fr = self.Incoterm.with_context(lang='fr_FR')
        self.assertEqual(Incoterm_fr.search([('name', 'ilike', 'usine')]), incoterm)
        self.assertFalse(self.Incoterm.search([('name', 'ilike', 'usine')]))

    def test_unlink(self):
        category = self.Category.create({'name': 'Gone', 'capacity_ids': [Command.create({'quantity': 1})]})
        capacity = category.capacity_ids
        category.unlink()
        self.assertIsNone(self.doc(category))
        self.assertFalse(category.exists())
        self.assertFalse(capacity.exists(), "ondelete=cascade of a many2one stored in MongoDB")
        self.assertIsNone(self.doc(capacity))

    def test_search_flushes_only_fields_it_reads(self):
        Tag = self.env['test_orm_mongodb.tag']
        tag = Tag.create({'name': 'Flushed', 'sequence': 1})
        tag.flush_recordset()
        tag.sequence = 2
        # like PostgreSQL, a dirty field the search does not read stays dirty,
        # even with its cached value invalidated
        Tag._invalidate_cache(['sequence'])
        self.assertEqual(Tag.search([('name', '=', 'Flushed')], order='id'), tag)
        self.assertEqual(Tag.search_count([('id', '=', tag.id)]), 1)
        self.assertEqual(Tag._read_group([('id', '=', tag.id)], [], ['__count']), [(1,)])
        tag.sequence = 2
        self.assertEqual(Tag.search([('sequence', '=', 2)], order='id'), tag)
        tag.sequence = 3
        self.assertEqual(Tag._read_group([('id', '=', tag.id)], ['sequence'], ['__count']), [(3, 1)])

    def test_search_then_read_is_one_round_trip(self):
        Tag = self.env['test_orm_mongodb.tag']
        tags = Tag.create([{'name': f'One trip {n}', 'sequence': 778 + n} for n in range(3)])
        self.env.flush_all()
        self.env.invalidate_all()
        domain = [('sequence', 'in', [778, 779, 780])]
        Collection = pymongo.collection.Collection
        with patch.object(Collection, 'aggregate', autospec=True, side_effect=Collection.aggregate) as aggregate:
            # the search runs with the read's projection: one pipeline, not an id search and a fetch
            self.assertEqual(
                Tag.search_read(domain, ['name', 'sequence'], order='sequence desc'),
                [{'id': tag.id, 'name': tag.name, 'sequence': tag.sequence} for tag in reversed(tags)],
            )
            self.assertEqual(aggregate.call_count, 1)
            # search_fetch alike, and the ids keep the search order
            self.assertEqual(Tag.search_fetch(domain, ['name'], order='sequence', limit=2), tags[:2])
            self.assertEqual(aggregate.call_count, 2)
            name_path = storage_mongodb._layout(Tag)['paths']['name']
            self.assertEqual(aggregate.call_args.args[1][-1], {'$project': {'_id': 1, name_path: 1}})
            # a search whose ids are used before any fetch runs once, with ids only
            self.assertEqual(Tag.search(domain, order='id').ids, tags.ids)
            self.assertEqual(aggregate.call_count, 3)
            self.assertEqual(aggregate.call_args.args[1][-1], {'$project': {'_id': 1}})
            self.assertEqual(Tag.search_count(domain), 3)

    def test_search_query_restricts_sql_added_before_its_use(self):
        """ A where clause added to the query of a MongoDB search, before its
        ids are used, applies on top of the search (account.move.line's
        search panel adds an EXISTS to the account.account search). """
        Tag = self.env['test_orm_mongodb.tag']
        tags = Tag.create([
            {'name': 'Query A', 'sequence': 911},
            {'name': 'Query B', 'sequence': 912},
            {'name': 'Query C', 'sequence': 913},
        ])
        self.env.flush_all()
        query = Tag._search([('sequence', 'in', (911, 912))])
        query.add_where(SQL("%s != %s", query.table.id, tags[0].id))
        self.assertEqual(query.get_result_ids(), (tags[1].id,))
        self.assertEqual(
            self.env.execute_query(query.select(SQL("DISTINCT %s", query.table.id))),
            [(tags[1].id,)],
        )

    def test_search_sql_has_the_found_ids(self):
        """ The SQL of a MongoDB search's query selects the found ids, also
        when rendered before the ids are used (product.template's
        _search_display_name puts ``_search(...).select()`` in a UNION). """
        Tag = self.env['test_orm_mongodb.tag']
        tags = Tag.create([
            {'name': 'Render A', 'sequence': 921},
            {'name': 'Render B', 'sequence': 922},
            {'name': 'Render C', 'sequence': 923},
        ])
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(
            Tag.search([('id', 'in', SQL("%s UNION ALL %s", Tag._search([('sequence', '=', 921)]).select(), Tag._search([('name', '=', 'Render C')]).select()))]),
            tags[0] + tags[2],
        )
        query = Tag._search([('sequence', '>', 921)], order='sequence desc')
        self.assertIn("unnest", str(query))
        self.assertEqual(
            self.env.execute_query(SQL("SELECT %s FROM %s WHERE %s ORDER BY %s", query.table.id, query.from_clause, query.where_clause, query.order)),
            [(tags[2].id,), (tags[1].id,)],
        )
        self.assertEqual(Tag.name_search('Render B', operator='='), [(tags[1].id, 'Render B')])
        self.assertEqual(Tag.name_search('Render A', operator='=', limit=1), [(tags[0].id, 'Render A')])
        query = Tag._search([('sequence', 'in', (921, 922))])
        query.order = SQL("%s DESC", query.table.id)
        self.assertEqual(query.get_result_ids(), (tags[1].id, tags[0].id))
        self.assertIn("DESC", str(query))
        query = Tag._search([('sequence', 'in', (921, 922))])
        self.assertEqual(query.get_result_ids(), (tags[0].id, tags[1].id))
        query.order = SQL("%s DESC", query.table.id)
        self.assertEqual(query.get_result_ids(), (tags[1].id, tags[0].id))

    def test_many2one_subsearches_run_together(self):
        Tag = self.env['test_orm_mongodb.tag']
        Link = self.env['test_orm_mongodb.pg_link']
        tag_a, tag_b = Tag.create([{'name': 'Facet A', 'sequence': 901}, {'name': 'Facet B', 'sequence': 902}])
        link = Link.create({'name': 'facet', 'tag_id': tag_a.id, 'restrict_tag_id': tag_b.id})
        Link.create({'name': 'other', 'tag_id': tag_b.id, 'restrict_tag_id': tag_a.id})
        self.env.flush_all()
        self.env.invalidate_all()
        Collection = pymongo.collection.Collection
        with patch.object(Collection, 'aggregate', autospec=True, side_effect=Collection.aggregate) as aggregate:
            # two many2one conditions on the same MongoDB comodel: one $facet round trip
            # answers both subsearches, their one-by-one runs come from the cache
            self.assertEqual(Link.search([('tag_id.sequence', '=', 901), ('restrict_tag_id.name', '=', 'Facet B')]), link)
            self.assertEqual(aggregate.call_count, 1)
            self.assertEqual(list(aggregate.call_args.args[1][0]), ['$facet'])
            # negative conditions take part in the same round trip
            self.assertEqual(
                Link.search([('tag_id.sequence', '!=', 902), ('restrict_tag_id', 'not any', [('sequence', '=', 901)])]),
                link,
            )
            self.assertEqual(aggregate.call_count, 2)
            # a single subsearch runs on its own, without a $facet
            self.assertEqual(Link.search([('tag_id.sequence', '=', 902)]).name, 'other')
            self.assertEqual(aggregate.call_count, 3)
            self.assertNotIn('$facet', aggregate.call_args.args[1][0])

    def test_repeated_search_is_one_round_trip(self):
        Tag = self.env['test_orm_mongodb.tag']
        tags = Tag.create([{'name': f'Round trip {n}', 'sequence': 777} for n in range(3)])
        self.env.flush_all()
        domain = [('sequence', '=', 777)]
        Collection = pymongo.collection.Collection
        with patch.object(Collection, 'aggregate', autospec=True, side_effect=Collection.aggregate) as aggregate:
            # the same search again in the transaction is served from the cache
            self.assertEqual(Tag.search(domain, order='id'), tags)
            self.assertEqual(Tag.search(domain, order='id'), tags)
            self.assertEqual(aggregate.call_count, 1)
            # so is a read_group, its id search and its group stage alike
            self.assertEqual(Tag._read_group(domain, [], ['__count']), [(3,)])
            round_trips = aggregate.call_count
            self.assertEqual(Tag._read_group(domain, [], ['__count']), [(3,)])
            self.assertEqual(aggregate.call_count, round_trips)
            # the transaction's own writes are visible to the next search
            tags[0].name = 'Round trip 0 renamed'
            self.assertEqual(Tag.search([('name', '=', 'Round trip 0 renamed')]), tags[0])
            tags[1].unlink()
            self.assertEqual(Tag.search(domain, order='id'), tags[0] | tags[2])
            self.assertEqual(Tag._read_group(domain, [], ['__count']), [(2,)])
            # so is what a savepoint rollback restores
            with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
                tags[2].unlink()
                self.assertEqual(Tag.search(domain, order='id'), tags[0])
                1 / 0
            self.assertEqual(Tag.search(domain, order='id'), tags[0] | tags[2])
            # also when the savepoint does not flush and the transaction cache was
            # replaced in between (the undo drops whichever cache is current)
            with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint(flush=False):
                tags[2].name = 'Round trip 2 renamed'
                self.env.flush_all()
                self.env.clear()
                self.assertEqual(Tag.search([('name', '=', 'Round trip 2 renamed')]), tags[2])
                1 / 0
            self.assertFalse(Tag.search([('name', '=', 'Round trip 2 renamed')]))
            self.assertEqual(Tag.search(domain, order='id'), tags[0] | tags[2])

    def test_unlink_set_null_is_flushed(self):
        Template = self.env['test_orm_mongodb.template']
        Variant = self.env['test_orm_mongodb.variant']
        template = Template.create({'name': 'Gone'})
        variant = Variant.create({'product_tmpl_id': template.id, 'default_code': 'V'})
        field = Variant._fields['product_tmpl_id']
        self.patch(field, 'ondelete', 'set null')
        self.patch(field, 'required', False)
        template.unlink()
        self.env.flush_all()
        variant.invalidate_recordset()
        self.assertFalse(variant.product_tmpl_id)
        self.assertEqual(variant.default_code, 'V')

    def test_unlink_set_null_is_a_foreign_key_update(self):
        Template = self.env['test_orm_mongodb.template']
        Variant = self.env['test_orm_mongodb.variant']
        template = Template.create({'name': 'Gone'})
        variant = Variant.create({'product_tmpl_id': template.id, 'default_code': 'V'})
        field = Variant._fields['product_tmpl_id']
        self.patch(field, 'ondelete', 'set null')
        self.patch(field, 'required', False)
        # like PostgreSQL's foreign key, nulling the reference runs no write()
        # override, whose own writes the delete would drop from the cache
        self.patch(type(Variant), 'write', lambda records, vals: self.fail(f"write({vals}) called"))
        template.unlink()
        self.env.flush_all()
        variant.invalidate_recordset()
        self.assertFalse(variant.product_tmpl_id)
        self.assertEqual(variant.default_code, 'V')

    def test_cascade_from_shadow_column_removes_documents(self):
        other = self.env['res.company'].create({'name': 'Doomed'})
        lock = self.Lock.create({'company_id': other.id})
        other.unlink()
        self.assertIsNone(self.doc(lock))
        self.assertFalse(self.Lock.with_context(active_test=False).search([('id', '=', lock.id)]))

    def test_selection_records_are_read_from_documents(self):
        lock = self.Lock.create({'company_id': self.company.id, 'lock_date_field': 'tax_lock_date'})
        selection = self.env['ir.model.fields.selection'].search([
            ('field_id.model', '=', self.Lock._name), ('field_id.name', '=', 'lock_date_field'),
            ('value', '=', 'tax_lock_date'),
        ])
        self.assertEqual(selection._get_records(), lock)

    def test_selection_records_ignore_company_fallback(self):
        Category = self.env['test_orm_mongodb.category']
        explicit = Category.create({'name': 'Explicit', 'property_cost_method': 'average'})
        self.env['ir.default'].set(Category._name, 'property_cost_method', 'average', company_id=self.env.company.id)
        Category.create({'name': 'Fallback'})
        selection = self.env['ir.model.fields.selection'].search([
            ('field_id.model', '=', Category._name), ('field_id.name', '=', 'property_cost_method'),
            ('value', '=', 'average'),
        ])
        self.assertEqual(selection._get_records(), explicit)

    def test_selection_ondelete_bypasses_failing_write(self):
        lock = self.Lock.create({'company_id': self.company.id, 'lock_date_field': 'tax_lock_date'})
        selection = self.env['ir.model.fields.selection'].search([
            ('field_id.model', '=', self.Lock._name), ('field_id.name', '=', 'lock_date_field'),
            ('value', '=', 'tax_lock_date'),
        ])
        field = self.Lock._fields['lock_date_field']
        with patch.object(field, 'ondelete', {'tax_lock_date': 'set null'}), \
                patch.object(type(self.Lock), 'write', side_effect=UserError("write() refused")):
            selection._process_ondelete()
        lock.invalidate_recordset()
        self.assertFalse(lock.lock_date_field)

    def test_selection_ondelete_bypass_keeps_other_companies(self):
        Category = self.env['test_orm_mongodb.category']
        other = self.env['res.company'].create({'name': 'Other company'})
        category = Category.create({'name': 'Both', 'property_cost_method': 'average'})
        category.with_company(other).property_cost_method = 'standard'
        selection = self.env['ir.model.fields.selection'].search([
            ('field_id.model', '=', Category._name), ('field_id.name', '=', 'property_cost_method'),
            ('value', '=', 'average'),
        ])
        field = Category._fields['property_cost_method']
        # also mirrored in PostgreSQL, like a column a report reads
        self.env.cr.execute(f'ALTER TABLE "{Category._table}" ADD COLUMN property_cost_method jsonb')
        with patch.object(field, 'ondelete', {'average': 'set null'}), \
                patch.object(type(Category), '_shadow_columns', ('property_cost_method',)), \
                patch.object(type(Category), 'write', side_effect=UserError("write() refused")):
            selection._process_ondelete()
        category.invalidate_recordset()
        self.assertFalse(category.property_cost_method)
        self.assertEqual(category.with_company(other).property_cost_method, 'standard')
        self.env.cr.execute(f'SELECT property_cost_method FROM "{Category._table}" WHERE id = %s', [category.id])
        self.assertNotIn(str(self.env.company.id), self.env.cr.fetchone()[0] or {})

    def test_cascade_skips_unlink_overrides(self):
        template = self.env['test_orm_mongodb.template'].create({'name': 'Desk'})
        Variant = self.env['test_orm_mongodb.variant']
        variant = Variant.create({'product_tmpl_id': template.id})
        # like a PostgreSQL foreign key, the cascade runs no unlink() override
        with patch.object(type(Variant), 'unlink', side_effect=AssertionError("unlink() called")):
            template.unlink()
        self.assertIsNone(self.doc(variant))
        self.assertFalse(Variant.search([('id', '=', variant.id)]))

    def test_documents_without_shadow_row_are_ignored(self):
        lock = self.Lock.create({'company_id': self.company.id, 'reason': 'orphan'})
        self.env.flush_all()
        self.env.cr.execute("DELETE FROM account_lock_exception WHERE id = %s", [lock.id])
        live = self.Lock.create([{'company_id': self.company.id, 'reason': 'orphan'} for _ in range(2)])
        with mute_logger('odoo.orm.storage_mongodb'):
            self.assertEqual(self.Lock.search([('reason', '=', 'orphan')], order='id', limit=2), live)
            self.assertEqual(self.Lock.search([('reason', '=', 'orphan')], order='id', offset=1), live[1])

    # -- domains and order ----------------------------------------------------

    def test_search_domains(self):
        other = self.env['res.company'].create({'name': 'Other Co'})
        a = self.Lock.create({'company_id': self.company.id, 'reason': 'Year end', 'lock_date': '2026-01-31'})
        b = self.Lock.create({'company_id': other.id, 'reason': 'tax 100%', 'lock_date': '2026-03-31',
                              'user_id': self.env.uid})
        c = self.Lock.create({'company_id': other.id, 'active': False})
        Lock = self.Lock.with_context(active_test=False)
        locks = a | b | c
        dom = [('id', 'in', locks.ids)]

        def search(domain, **kw):
            return Lock.search(dom + domain, **kw)

        self.assertEqual(self.Lock.search(dom), a | b, "active_test applies")
        self.assertEqual(search([('user_id', '=', False)]), a | c)
        self.assertEqual(search([('user_id', '!=', False)]), b)
        self.assertEqual(search([('reason', 'not in', ['tax 100%'])]), a | c, "NULL is not in any set")
        self.assertEqual(search([('user_id', 'not in', [False])]), b)
        self.assertEqual(search([('reason', '<', 'Z')]), a | c, "unset Char compares as ''")
        self.assertEqual(search([('reason', '>', '')]), a | b)
        self.assertEqual(search([('active', '=', False)]), c)
        self.assertEqual(search([('lock_date', '>', '2026-02-01')]), b)
        self.assertEqual(search([('lock_date', '<=', '2026-03-31')]), a | b)
        self.assertEqual(search([('reason', 'ilike', 'YEAR')]), a)
        self.assertEqual(search([('reason', 'like', 'YEAR')]), Lock)
        self.assertEqual(search([('reason', 'not ilike', 'year')]), b | c, "not ilike matches NULL")
        self.assertEqual(search([('reason', '=like', 'tax 1_0%')]), b)
        self.assertEqual(search([('reason', '=ilike', 'tax 1_0')]), Lock, "_ matches one character")
        self.assertEqual(search([('company_id.name', '=', 'Other Co')]), b | c)
        self.assertEqual(search(['|', ('reason', '=', 'Year end'), ('active', '=', False)]), a | c)
        self.assertEqual(search(['!', ('company_id', '=', other.id)]), a)
        self.assertEqual(Lock.search_count(dom + [('company_id', '=', other.id)]), 2)

    def test_search_relations_between_mongodb_models(self):
        big = self.Category.create({'name': 'Big', 'capacity_ids': [Command.create({'quantity': 10})]})
        small = self.Category.create({'name': 'Small', 'capacity_ids': [Command.create({'quantity': 1})]})
        self.Category.create({'name': 'Empty'})
        cats = self.Category.search([('name', 'in', ['Big', 'Small', 'Empty'])])
        self.assertEqual(cats.filtered_domain([('capacity_ids.quantity', '>', 5)]), big)
        self.assertEqual(self.Category.search([('id', 'in', cats.ids), ('capacity_ids.quantity', '>', 5)]), big)
        self.assertEqual(self.Category.search([('id', 'in', cats.ids), ('capacity_ids', '=', False)]).name, 'Empty')
        self.assertEqual(self.Capacity.search([('storage_category_id.name', '=', 'Small')]), small.capacity_ids)

    def test_order_limit_offset(self):
        a = self.Lock.create({'company_id': self.company.id, 'reason': 'b', 'lock_date': '2026-01-01'})
        b = self.Lock.create({'company_id': self.company.id, 'reason': 'a'})
        c = self.Lock.create({'company_id': self.company.id, 'reason': 'c', 'lock_date': '2026-02-01'})
        dom = [('id', 'in', (a | b | c).ids)]
        self.assertEqual(self.Lock.search(dom, order='reason').ids, [b.id, a.id, c.id])
        self.assertEqual(self.Lock.search(dom, order='reason desc').ids, [c.id, a.id, b.id])
        # PostgreSQL puts NULLs last ascending and first descending
        self.assertEqual(self.Lock.search(dom, order='lock_date').ids, [a.id, c.id, b.id])
        self.assertEqual(self.Lock.search(dom, order='lock_date desc').ids, [b.id, c.id, a.id])
        self.assertEqual(self.Lock.search(dom, order='lock_date asc nulls first').ids, [b.id, a.id, c.id])
        self.assertEqual(self.Lock.search(dom, order='reason', limit=1, offset=1).ids, [a.id])

    def test_record_rules(self):
        self.Incoterm.create([{'code': 'FOB'}, {'code': 'HID'}])
        user = self.env['res.users'].create({'name': 'U', 'login': 'mongo_rule_user',
                                             'group_ids': [Command.link(self.env.ref('base.group_user').id)]})
        self.env.ref('test_orm_mongodb.access_test_orm_mongodb_incoterm').domain = "[('code', '!=', 'HID')]"
        codes = self.Incoterm.with_user(user).search([('code', 'in', ['FOB', 'HID'])]).mapped('code')
        self.assertEqual(codes, ['FOB'])

    # -- PostgreSQL models joining MongoDB models -----------------------------

    def test_custom_sql_domain(self):
        Tag = self.env['test_orm_mongodb.tag']
        tags = Tag.create([{'name': f'Custom {i}'} for i in range(4)])
        even = Domain.custom(to_sql=lambda table: SQL("%s %% 2 = 0", table.id))
        self.assertEqual(Tag.search(Domain('id', 'in', tags.ids) & even), tags.filtered(lambda t: t.id % 2 == 0))
        self.assertEqual(Tag.search(Domain('id', 'in', tags.ids) & ~even), tags.filtered(lambda t: t.id % 2))

    def test_like_on_html_translated_field(self):
        Template = self.env['test_orm_mongodb.template']
        template = Template.create({'name': 'Html', 'description': '<p>Name search</p>'})
        domain = [('id', '=', template.id)]
        self.assertEqual(Template.search(domain + [('description', 'ilike', 'n%a%m%e')]), template)
        self.assertFalse(Template.search(domain + [('description', 'ilike', 'missing')]))
        self.assertEqual(Template.search(domain + [('description', 'not ilike', 'missing')]), template)

    def test_html_translated_field_falls_back_to_english(self):
        self.env['res.lang']._activate_lang('fr_FR')
        Template = self.env['test_orm_mongodb.template']
        template = Template.create({'name': 'Html', 'description': '<p>English only</p>'})
        self.env.flush_all()
        template.invalidate_recordset()
        # like PostgreSQL, a missing translation reads as the English value
        self.assertEqual(
            template.with_context(lang='fr_FR').description,
            '<p>English only</p>',
        )

    def test_translation_import_updates_documents(self):
        self.env['res.lang']._activate_lang('fr_FR')
        Template = self.env['test_orm_mongodb.template']
        template = Template.create({'name': 'Chair', 'description': '<p>Chair</p>'})
        self.env['ir.model.data'].create({
            'module': 'test_orm_mongodb', 'name': 'template_chair',
            'model': Template._name, 'res_id': template.id,
        })
        xmlid = 'test_orm_mongodb.template_chair'
        importer = TranslationImporter(self.env.cr, verbose=False)
        importer.model_translations[Template._name]['name'][xmlid]['fr_FR'] = 'Chaise'
        importer.model_terms_translations[Template._name]['description'][xmlid]['Chair']['fr_FR'] = 'Chaise'
        importer.save()
        self.assertEqual(self.doc(template)['name'], {'en_US': 'Chair', 'fr_FR': 'Chaise'})
        template_fr = template.with_context(lang='fr_FR')
        self.assertEqual(template_fr.name, 'Chaise')
        self.assertEqual(template_fr.description, '<p>Chaise</p>')

    def test_postgresql_model_joins_through_shadow_table(self):
        incoterm = self.Incoterm.create({'code': 'CIF'})
        link = self.env['test_orm_mongodb.pg_link'].create({'name': 'l', 'incoterm_id': incoterm.id})
        Link = self.env['test_orm_mongodb.pg_link']
        self.assertEqual(Link.search([('incoterm_id.code', '=', 'CIF')]), link)
        self.assertEqual(link.incoterm_id.code, 'CIF')
        incoterm.unlink()
        self.assertFalse(link.exists(), "ondelete=cascade runs through the shadow table")

    # -- indexes ----------------------------------------------------------------

    def test_indexes_from_spec(self):
        info = storage_mongodb.get_collection(self.Expression).index_information()
        keys = {tuple(map(tuple, index['key'])): index for index in info.values()}
        unique = keys[('reportLineId', 1), ('label', 1)]
        self.assertTrue(unique['unique'])
        self.assertIn((('engine', 1), ('formula', 1), ('_id', 1)), keys)
        self.assertIn((('code', 1),), {tuple(map(tuple, i['key'])) for i in
                                        storage_mongodb.get_collection(self.Incoterm).index_information().values()})

    def test_unique_index(self):
        self.Expression.create({'report_line_id': 1, 'label': 'balance'})
        # missing keys do not collide, like NULLs in a PostgreSQL unique constraint
        self.Expression.create([{'report_line_id': 1}, {'report_line_id': 1}])
        with self.assertRaises(psycopg2.errors.UniqueViolation), self.env.cr.savepoint():
            self.Expression.create({'report_line_id': 1, 'label': 'balance'})

    def test_unique_violation_like_postgresql(self):
        self.Expression.create({'report_line_id': 1, 'label': 'balance'})
        with self.assertRaises(psycopg2.errors.UniqueViolation) as caught, self.env.cr.savepoint():
            self.Expression.create({'report_line_id': 1, 'label': 'balance'})
        # the same table and constraint in PostgreSQL raise the error to match
        name = 'account_report_expression_report_line_id_label_key'
        self.env.cr.execute(SQL(
            "CREATE TEMPORARY TABLE unique_check (report_line_id int, label varchar, CONSTRAINT %s UNIQUE (report_line_id, label))",
            SQL.identifier(name)))
        with self.assertRaises(psycopg2.errors.UniqueViolation) as expected, self.env.cr.savepoint(), mute_logger('odoo.sql_db'):
            self.env.cr.execute("INSERT INTO unique_check VALUES (1, 'balance'), (1, 'balance')")
        error, pg_error = caught.exception, expected.exception
        self.assertEqual(str(error), str(pg_error))
        self.assertEqual(error.pgcode, pg_error.pgcode)
        for attr in ('sqlstate', 'message_primary', 'message_detail', 'constraint_name', 'column_name'):
            self.assertEqual(getattr(error.diag, attr), getattr(pg_error.diag, attr), attr)
        self.assertEqual(error.diag.table_name, 'account_report_expression')
        self.assertIn('Key (report_line_id, label)=(1, balance) already exists.', self.Expression._sql_error_to_message(error))
        # a unique constraint of the model names the error and orders its key
        constraint = models.Constraint('UNIQUE (label, report_line_id)')
        with patch.object(type(self.Expression), '_table_objects', {'account_report_expression_label_uniq': constraint}), \
                self.assertRaises(psycopg2.errors.UniqueViolation) as caught, self.env.cr.savepoint():
            self.Expression.create({'report_line_id': 1, 'label': 'balance'})
        self.assertEqual(caught.exception.diag.constraint_name, 'account_report_expression_label_uniq')
        self.assertEqual(caught.exception.diag.message_detail, 'Key (label, report_line_id)=(balance, 1) already exists.')

    def test_partial_unique_index(self):
        collection = storage_mongodb.get_collection(self.Expression)
        spec_indexes = storage_mongodb._layout(self.Expression)['indexes']
        partial = [
            dict(index, partialFilterExpression={'formula': 'posted'}) if index.get('unique') else index
            for index in spec_indexes
        ]
        # an index someone else made on the same keys is left alone
        collection.create_index([('reportLineId', 1), ('label', 1)], name='external')
        self.addCleanup(collection.drop_index, 'external')
        storage_mongodb._create_indexes(collection, partial)
        try:
            self.assertIn('external', collection.index_information())
            unique = [info for info in collection.index_information().values() if info.get('unique')]
            self.assertEqual(len(unique), 1, "the index of the previous filter is replaced")
            # the savepoint removes the documents before the spec index is restored
            with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
                vals = {'report_line_id': 1, 'label': 'balance'}
                self.Expression.create([vals | {'formula': 'draft'}, vals | {'formula': 'draft'}, vals])
                self.Expression.create(vals | {'formula': 'posted'})
                # a missing key still never collides inside the filter
                self.Expression.create([{'report_line_id': 1, 'formula': 'posted'}] * 2)
                with self.assertRaises(psycopg2.errors.UniqueViolation), self.env.cr.savepoint():
                    self.Expression.create(vals | {'formula': 'posted'})
                # a filter the documents violate fails without dropping the current index
                with self.assertRaises(pymongo.errors.DuplicateKeyError):
                    storage_mongodb._create_indexes(collection, spec_indexes)
                self.assertEqual([info['partialFilterExpression'] for info in collection.index_information().values()
                                  if info.get('unique')], [{'$and': [{'reportLineId': {'$exists': True}, 'label': {'$exists': True}},
                                                                    {'formula': 'posted'}]}])
                1 / 0
        finally:
            storage_mongodb._create_indexes(collection, spec_indexes)
        restored = [info for info in collection.index_information().values() if info.get('unique')]
        self.assertEqual([info['partialFilterExpression'] for info in restored],
                         [{'reportLineId': {'$exists': True}, 'label': {'$exists': True}}])

    # -- transactions -------------------------------------------------------------

    def test_savepoint_rollback_undoes_documents(self):
        lock = self.Lock.create({'company_id': self.company.id, 'reason': 'kept'})
        self.env.flush_all()
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            created = self.Lock.create({'company_id': self.company.id, 'reason': 'undone'})
            lock.reason = 'changed'
            self.env.flush_all()
            self.assertEqual(self.doc(lock)['reason'], 'changed')
            1 / 0
        self.assertIsNone(self.doc(created))
        self.assertEqual(self.doc(lock)['reason'], 'kept')

        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            lock.unlink()
            self.assertIsNone(self.doc(lock))
            1 / 0
        self.assertEqual(self.doc(lock)['reason'], 'kept')

    def test_test_cursor_commit_keeps_undo_on_real_cursor(self):
        mark = self.env.cr._undo_mark()
        with self.registry_test_mode(), self.registry.cursor() as cr:
            env = self.env(cr=cr)
            lock = env['test_orm_mongodb.lock_exception'].create({'company_id': self.company.id})
        self.assertIsNotNone(self.doc(lock))
        self.assertGreater(self.env.cr._undo_mark(), mark, "committing a test cursor only releases its savepoint")
        self.env.cr._undo_to(mark)
        self.assertIsNone(self.doc(lock))

    def test_test_cursor_rollback_undoes_documents(self):
        with self.registry_test_mode(), self.registry.cursor() as cr:
            env = self.env(cr=cr)
            lock = env['test_orm_mongodb.lock_exception'].create({'company_id': self.company.id})
            env.flush_all()
            self.assertIsNotNone(self.doc(lock))
            cr.rollback()
        self.assertIsNone(self.doc(lock))

    # -- fail closed ------------------------------------------------------------

    def test_other_database_fails_closed(self):
        with patch.dict(os.environ, {'ODOO_MONGODB_DATABASE': 'odoo_prod'}):
            with self.assertRaises(storage_mongodb.StorageError):
                storage_mongodb.get_database()
            with self.assertRaises(storage_mongodb.StorageError), self.env.cr.savepoint():
                self.Lock.create({'company_id': self.company.id})

    def test_spec_is_pinned(self):
        storage_mongodb._spec_tables.cache_clear()
        self.addCleanup(storage_mongodb._spec_tables.cache_clear)
        with patch.object(storage_mongodb, 'SPEC_SHA256', '0' * 64), self.assertRaises(storage_mongodb.StorageError):
            storage_mongodb._spec_tables()

    def test_unmapped_column_fails_closed(self):
        layouts = self.registry.__dict__['_mongodb_layouts']
        self.addCleanup(layouts.update, dict(layouts))
        layouts.pop(self.Incoterm._name)
        with patch.object(type(self.Incoterm), '_table', 'account_lock_exception'):
            with self.assertRaisesRegex(storage_mongodb.StorageError, "'code' is not in the signed mapping"):
                storage_mongodb._layout(self.Incoterm)

    @mute_logger('odoo.sql_db')
    def test_unsupported_operations_fail_closed(self):
        with self.assertRaises(NotImplementedError):
            self.env['test_orm_mongodb.tag']._read_group([], ['link_ids.name'], ['__count'])
        with self.assertRaises(NotImplementedError):
            self.Lock.search([], order='display_name')
