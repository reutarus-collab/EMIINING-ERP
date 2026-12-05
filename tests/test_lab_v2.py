"""Formulation Lab v2: Ca:avP, P indicators, DM-basis dairy lines, SID Lys:ME ratio, species on generated profiles."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_nutrition_routes import NutritionRouteTests as Base
import services.formulation_engine as fe
from services.models import IngredientNutrient, RequirementProfile


class LabV2(Base):
    def put(self, ing, **vals):
        for code, v in vals.items():
            self.post('/api/nutrition/ingredient-values', json={'cells': [
                {'ingredient_id': ing.id, 'code': code, 'value': v, 'source': 'test lab'}]})

    def test_ca_p_alias_is_available_phosphorus_and_total_p_is_explicit(self):
        self.assertEqual(fe.RATIO_ALIASES['ca p'], ('CA', 'AVP', 1.0))
        self.assertEqual(fe.RATIO_ALIASES['ca tp'], ('CA', 'TP', 1.0))

    def test_dairy_template_is_dm_basis_with_ca_avp(self):
        p = RequirementProfile.query.filter_by(name='Dairy concentrate (from your sheet)').one()
        by = {(l.nutrient_code, l.per): l for l in p.lines}
        for code in ('NDF', 'ADF', 'CA'):
            self.assertIn((code, 'dm'), by, code)
        self.assertEqual(by[('NDF', 'dm')].min_value, 22)
        self.assertIn(('CA', 'AVP'), by)
        self.assertNotIn(('CA', 'TP'), by)

    def test_phosphorus_indicators_are_reported_but_never_enforced(self):
        self.put(self.maize, CP=8, ME=3.3, TP=0.28, AVP=0.08, SID_LYS=0.22)
        self.put(self.soya, CP=44, ME=2.5, TP=0.65, AVP=0.20, SID_LYS=2.6)
        lines = [dict(code='CP', per='asfed', scale=1, min=10, max=None)]
        v = self.post('/api/nutrition/verify', json={'recipe': [
            {'ingredient_id': self.maize.id, 'pct': 70}, {'ingredient_id': self.soya.id, 'pct': 30}], 'lines': lines}).get_json()
        ind = v['indicators']
        self.assertAlmostEqual(ind['TP'], 0.7 * 0.28 + 0.3 * 0.65, places=3)
        self.assertAlmostEqual(ind['AVP'], 0.7 * 0.08 + 0.3 * 0.20, places=3)
        self.assertAlmostEqual(ind['PHYTATE_P'], ind['TP'] - ind['AVP'], places=3)
        self.assertEqual(v['status'], 'pass')            # no P limit exists, so P can never fail the formula

    def test_generated_profile_enforces_lys_per_me_so_ratio_holds_at_any_energy(self):
        preset = self.post('/api/nutrition/presets', json={
            'name': 'Pig grower', 'genotype': 'Owner', 'stage': 'Grower', 'sid_lys_g_mcal': 3.0,
            'ideal_aa': {'SID_MET': 30.0}, 'me_min_mcal': 3.0, 'me_max_mcal': 3.5, 'source': 'Owner sheet'}).get_json()
        g = self.post('/api/nutrition/profiles/generate', json={
            'preset_id': preset['id'], 'target_me_mcal': 3.2, 'name': 'Pig grower 3.2', 'species': 'pig'}).get_json()
        prof = RequirementProfile.query.get(g['id'])
        self.assertEqual(prof.species, 'pig')
        lys = next(l for l in prof.lines if l.nutrient_code == 'SID_LYS')
        self.assertEqual((lys.per, lys.scale, lys.min_value), ('ME', 10, 3.0))
        # a formula at ME 3.5 with lysine only high enough for 3.2 Mcal must FAIL (the old flat-% line let it pass)
        self.put(self.maize, ME=3.5, SID_LYS=0.33)
        self.put(self.soya, ME=3.5, SID_LYS=0.33)
        for code in ('SID_MET',):
            self.put(self.maize, **{code: 0.15}); self.put(self.soya, **{code: 0.15})
        lines = [dict(code='SID_LYS', per='ME', scale=10, min=3.0, max=None)]
        v = self.post('/api/nutrition/verify', json={'recipe': [{'ingredient_id': self.maize.id, 'pct': 100}], 'lines': lines}).get_json()
        self.assertEqual(v['status'], 'fail')            # 0.33 % * 10 / 3.5 = 0.943 g/Mcal < 3.0

    def test_dairy_dm_line_divides_by_dry_matter(self):
        self.put(self.maize, DM=88, NDF=30, ADF=10)
        lines = [dict(code='NDF', per='dm', scale=1, min=30, max=None)]
        v = self.post('/api/nutrition/verify', json={'recipe': [{'ingredient_id': self.maize.id, 'pct': 100}], 'lines': lines}).get_json()
        self.assertAlmostEqual(v['lines'][0]['value'], 30 * 0.88 / 0.88, places=3)   # value per kg DM equals the stored DM-basis value


if __name__ == '__main__':
    unittest.main()
