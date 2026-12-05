"""Formula archive/restore and per-formula manual ingredient cost."""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(__file__))
from test_gate_override import GateOverrideTests as G
from services.db import db
from services.models import FeedIngredient, ProductionRun, SavedFormula


class ArchiveManualCostTests(G):
    def client_as(self, role='admin'):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = self.ids[role]
        return c

    def formulas(self, include_archived=False):
        q = '?include_archived=1' if include_archived else ''
        return self.client_as().get('/api/factory/formulas' + q).get_json()

    def test_archive_hides_from_default_list_but_keeps_it_in_the_library(self):
        self.assertEqual(len(self.formulas()), 1)
        r = self.client_as().post(f'/api/factory/formulas/{self.formula.id}/archive')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.formulas(), [])
        rows = self.formulas(True)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['is_archived'])

    def test_restore_brings_it_back(self):
        c = self.client_as()
        c.post(f'/api/factory/formulas/{self.formula.id}/archive')
        c.post(f'/api/factory/formulas/{self.formula.id}/restore')
        rows = self.formulas()
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]['is_archived'])

    def test_archived_formula_cannot_be_produced(self):
        self.client_as().post(f'/api/factory/formulas/{self.formula.id}/archive')
        r = self.produce('admin', override=True, override_reason='trying to sneak past the archive gate')
        self.assertEqual(r.status_code, 409)
        self.assertIn('archived', r.get_json()['message'].lower())
        self.assertEqual(ProductionRun.query.count(), 0)

    def test_sales_style_roles_cannot_archive(self):
        c = self.app.test_client()
        from services.models import User
        u = User(username='till', role='sales', location='FAC-01'); u.set_password('1234')
        db.session.add(u); db.session.commit()
        with c.session_transaction() as s:
            s['user_id'] = u.id
        self.assertEqual(c.post(f'/api/factory/formulas/{self.formula.id}/archive').status_code, 403)

    def test_manual_cost_changes_formula_cost_and_is_flagged(self):
        c = self.client_as()
        base = self.formulas()[0]
        self.assertEqual(base['cost_per_kg'], 40.0)
        body = {'id': self.formula.id, 'name': 'Grower 1', 'notes': '',
                'lines': [{'ingredient_id': self.raw.id, 'pct': 100, 'manual_cost': 55.5}]}
        r = c.post('/api/factory/formulas', json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = self.formulas()[0]
        self.assertEqual(row['cost_per_kg'], 55.5)
        self.assertTrue(row['lines'][0]['is_manual'])
        # live ingredient cost and stock valuation are untouched
        self.assertEqual(FeedIngredient.query.get(self.raw.id).cost_per_kg, 40.0)

    def test_blank_or_zero_manual_cost_falls_back_to_live_cost(self):
        c = self.client_as()
        for blank in (None, '', 0):
            body = {'id': self.formula.id, 'name': 'Grower 1', 'notes': '',
                    'lines': [{'ingredient_id': self.raw.id, 'pct': 100, 'manual_cost': blank}]}
            self.assertEqual(c.post('/api/factory/formulas', json=body).status_code, 200)
            row = self.formulas()[0]
            self.assertEqual(row['cost_per_kg'], 40.0)
            self.assertFalse(row['lines'][0]['is_manual'])

    def test_bad_manual_cost_is_rejected(self):
        c = self.client_as()
        for bad in (-5, 'abc', 1e9):
            body = {'id': self.formula.id, 'name': 'Grower 1', 'notes': '',
                    'lines': [{'ingredient_id': self.raw.id, 'pct': 100, 'manual_cost': bad}]}
            self.assertEqual(c.post('/api/factory/formulas', json=body).status_code, 400, bad)


if __name__ == '__main__':
    import unittest
    unittest.main()


class PriceListFavouritesTests(G):
    def setUp(self):
        super().setUp()
        self.feed.is_favourite = False
        db.session.commit()

    def client_as(self, role='admin'):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = self.ids[role]
        return c

    def test_price_list_is_empty_until_something_is_starred(self):
        r = self.client_as().get('/api/price-list.pdf')
        self.assertEqual(r.status_code, 404)
        self.assertIn('starred', r.get_json()['message'])

    def test_price_list_contains_only_starred_items(self):
        c = self.client_as()
        self.assertEqual(c.post('/api/admin/favourite', json={'id': self.feed.id, 'favourite': True}).status_code, 200)
        r = c.get('/api/price-list.pdf')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data.startswith(b'%PDF'))
        c.post('/api/admin/favourite', json={'id': self.feed.id, 'favourite': False})
        self.assertEqual(c.get('/api/price-list.pdf').status_code, 404)

    def test_only_admin_can_star(self):
        r = self.client_as('factory').post('/api/admin/favourite', json={'id': self.feed.id, 'favourite': True})
        self.assertEqual(r.status_code, 403)

    def test_flag_is_exposed_to_the_admin_price_table(self):
        c = self.client_as()
        c.post('/api/admin/favourite', json={'id': self.feed.id, 'favourite': True})
        rows = {x['id']: x for x in c.get('/api/admin/prices').get_json()}
        self.assertTrue(rows[self.feed.id]['is_favourite'])
        self.assertFalse(rows[self.raw.id]['is_favourite'])
