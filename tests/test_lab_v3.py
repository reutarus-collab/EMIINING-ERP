"""Lab v3: standard profiles, Ca/P on DM, ME bridge, warning gating, zero cap, replacement price."""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(__file__))
from test_nutrition_routes import NutritionRouteTests as Base
import services.formulation_engine as fe
from services.models import RequirementProfile, FeedIngredient


class LabV3(Base):
    def put(self, ing, **vals):
        for code, v in vals.items():
            self.post('/api/nutrition/ingredient-values', json={'cells': [
                {'ingredient_id': ing.id, 'code': code, 'value': v, 'source': 'test'}]})

    def test_standard_profiles_load_once_and_carry_sources(self):
        a = self.post('/api/nutrition/profiles/load-standard', json={}).get_json()
        self.assertEqual(a['created'], 36)
        b = self.post('/api/nutrition/profiles/load-standard', json={}).get_json()
        self.assertEqual(b['created'], 0)
        cobb = RequirementProfile.query.filter_by(name='Cobb 500 - Starter (0-12 d)').one()
        by = {(l.nutrient_code, l.per): l for l in cobb.lines}
        self.assertAlmostEqual(by[('SID_LYS', 'ME_KCAL')].min_value, 4.345, places=3)   # 1.26 % at 2900 kcal
        self.assertAlmostEqual(by[('CA', 'dm')].min_value, 0.96 / 0.88, places=3)       # as-fed spec -> DM
        self.assertEqual(by[('SID_MET', 'SID_LYS')].min_value, 38)
        self.assertIn('Cobb', cobb.source)
        self.assertEqual(RequirementProfile.query.filter_by(species='pig').count(), 13)
        self.assertTrue(RequirementProfile.query.filter_by(species='ruminant').count() >= 10)
        self.assertEqual(RequirementProfile.query.filter(RequirementProfile.name.like('Hy-Line W-36%')).count(), 8)

    def test_ca_and_p_are_dm_basis_in_every_profile(self):
        self.post('/api/nutrition/profiles/load-standard', json={})
        for p in RequirementProfile.query.all():
            for l in p.lines:
                if l.nutrient_code in ('CA', 'TP', 'AVP') and l.per in ('asfed', 'dm'):
                    self.assertEqual(l.per, 'dm', p.name)
                self.assertNotEqual((l.nutrient_code, l.per), ('CA', 'TP'), p.name)

    def test_me_in_mcal_serves_a_kcal_line(self):
        self.put(self.maize, ME=3.3, DM=88)
        lines = [dict(code='ME_KCAL', per='asfed', scale=1, min=3000, max=None)]
        v = self.post('/api/nutrition/verify', json={'recipe': [{'ingredient_id': self.maize.id, 'pct': 100}], 'lines': lines}).get_json()
        self.assertEqual(v['lines'][0]['status'], 'pass')
        self.assertAlmostEqual(v['lines'][0]['value'], 3300, places=0)

    def test_rdp_rup_warnings_only_when_profile_uses_them(self):
        self.put(self.maize, CP=8, RDP=60, RUP=30)          # 90 % of CP: would warn
        rec = [{'ingredient_id': self.maize.id, 'pct': 100}]
        poultry = self.post('/api/nutrition/verify', json={'recipe': rec, 'lines': [dict(code='CP', per='asfed', scale=1, min=1, max=None)]}).get_json()
        self.assertFalse(any('RDP' in w for w in poultry['warnings']))
        rum = self.post('/api/nutrition/verify', json={'recipe': rec, 'lines': [dict(code='RDP', per='CP', scale=100, min=1, max=None)]}).get_json()
        self.assertTrue(any('RDP' in w for w in rum['warnings']))

    def test_zero_max_inclusion_bans_the_ingredient(self):
        from routes.nutrition import _info
        self.maize.max_inclusion_pct = 0.0
        from services.db import db
        db.session.commit()
        with self.app.test_request_context():
            self.assertEqual(_info([self.maize.id])[self.maize.id]['max_pct'], 0.0)

    def test_replacement_price_beats_stock_cost(self):
        from routes.nutrition import _info
        r = self.post('/api/nutrition/replacement-prices', json={'prices': {str(self.maize.id): 77.5}}).get_json()
        self.assertEqual(r['saved'], 1)
        with self.app.test_request_context():
            i = _info([self.maize.id])[self.maize.id]
        self.assertEqual((i['price'], i['price_basis']), (77.5, 'replacement price'))


if __name__ == '__main__':
    unittest.main()
