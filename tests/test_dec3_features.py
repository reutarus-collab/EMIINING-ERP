"""Supplier payables, cancelling sales, production conversion cost, manual costs and the reporting layer."""
import os
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ.setdefault('SECRET_KEY', 'test-only-secret-key-not-for-deployment')

from flask.testing import FlaskClient
from werkzeug.datastructures import Headers

from app import create_app
from services import analytics
from services.db import db
from services.models import (
    Account, Customer, CustomerDebtEntry, CustomerPayment, DailySummary, FeedIngredient, GeneralLedgerEntry,
    GoodsReceiptLine, GoodsReceiptNote, ItemPrice, Location, LocationStock, OrderHeader, ProductionRun,
    PurchaseOrderHeader, PurchaseOrderLine, SalesRefund, SavedFormula, SavedFormulaLine, Supplier, SupplierTxn,
    TillSession, User)


class KeyedClient(FlaskClient):
    def open(self, *args, **kwargs):
        path = str(args[0]) if args else ''
        if str(kwargs.get('method', 'GET')).upper() == 'POST' and not path.startswith('/api/pos/checkout'):
            headers = Headers(kwargs.get('headers') or {})
            if 'Idempotency-Key' not in headers:
                headers.add('Idempotency-Key', str(uuid.uuid4()))
            kwargs['headers'] = headers
        return super().open(*args, **kwargs)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='emining-dec3-')
        self.app = create_app({'TESTING': True, 'SECRET_KEY': 'test-only-secret-key-not-for-deployment',
                               'FORMULA_GATE_MODE': 'grace',
                               'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + os.path.join(self.tmp.name, 't.db')})
        self.app.test_client_class = KeyedClient
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.factory = Location(name='Factory', code='FAC-01', location_type='FACTORY')
        self.shop = Location(name='Kambi Shop', code='RET-01', location_type='BRANCH_STORE')
        db.session.add_all([self.factory, self.shop])
        db.session.flush()
        self.ids = {}
        for username, role, loc in (('boss', 'admin', self.factory), ('acct', 'accountant', self.factory),
                                    ('cashier', 'sales', self.shop), ('cashier2', 'sales', self.shop)):
            u = User(username=username, role=role, location=loc.code)
            u.set_password('7351')
            db.session.add(u)
            db.session.flush()
            u.location_id = loc.id
            self.ids[username] = u.id
        self.feed = FeedIngredient(name='Layers Mash', category='Finished Feed', cost_per_kg=50.0,
                                   retail_price_per_kg=70.0, bag_size_kg=70.0)
        self.maize = FeedIngredient(name='Maize', category='Raw - Energy', cost_per_kg=40.0)
        self.soya = FeedIngredient(name='Soya', category='Raw - Protein', cost_per_kg=80.0)
        db.session.add_all([self.feed, self.maize, self.soya])
        db.session.flush()
        db.session.add_all([
            LocationStock(location_id=self.shop.id, ingredient_id=self.feed.id, quantity_kg=500.0, unit_cost_per_kg=50.0),
            LocationStock(location_id=self.factory.id, ingredient_id=self.maize.id, quantity_kg=1000.0, unit_cost_per_kg=40.0),
            LocationStock(location_id=self.factory.id, ingredient_id=self.soya.id, quantity_kg=500.0, unit_cost_per_kg=80.0)])
        for tid, who in ((1, 'cashier'), (2, 'cashier2')):
            db.session.add(TillSession(location_id=self.shop.id, cashier_name=who, opening_cash=1000.0,
                                       expected_cash=1000.0, status='OPEN', open_key='%s:%s' % (self.shop.id, who)))
        self.customer = Customer(name='Mama Njeri', phone='0712345678', location_id=self.shop.id,
                                 current_balance=0.0, credit_limit=100000.0)
        db.session.add(self.customer)
        db.session.commit()
        self.till = {u: TillSession.query.filter_by(cashier_name=u).one().id for u in ('cashier', 'cashier2')}

    def tearDown(self):
        db.session.remove()
        db.engine.dispose()
        self.ctx.pop()
        self.tmp.cleanup()

    def client(self, username):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s['user_id'] = self.ids[username]
        return c

    def sell(self, username='cashier', kg=10, payments=None, customer=None):
        payments = payments or [{'payment_method': 'CASH', 'amount': kg * 70.0}]
        body = {'location_id': self.shop.id, 'till_session_id': self.till[username],
                'cart': [{'ingredient_id': self.feed.id, 'unit_type': 'KG', 'qty': kg, 'bag_size_kg': 1}],
                'payments': payments}
        if customer:
            body['customer_id'] = customer
        r = self.client(username).post('/api/pos/checkout', json=body, headers={'Idempotency-Key': str(uuid.uuid4())})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return OrderHeader.query.filter_by(sale_id=r.get_json()['data']['sale_id']).one()

    def shop_stock(self):
        db.session.expire_all()
        return LocationStock.query.filter_by(location_id=self.shop.id, ingredient_id=self.feed.id).one().quantity_kg

    def account_balance(self, code):
        db.session.expire_all()
        rows = GeneralLedgerEntry.query.filter_by(account_code=code).all()
        return round(sum((r.debit or 0) - (r.credit or 0) for r in rows), 2)


class VoidSaleTests(Base):
    def test_cancelling_a_credit_sale_undoes_stock_debt_and_books(self):
        before = {c: self.account_balance(c) for c in ('1300', '4000', '5000', '1200')}
        order = self.sell(kg=10, payments=[{'payment_method': 'CREDIT', 'amount': 700.0}], customer=self.customer.id)
        self.assertEqual(self.shop_stock(), 490.0)
        db.session.expire_all()
        self.assertEqual(Customer.query.get(self.customer.id).current_balance, 700.0)
        r = self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Wrong customer picked'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()['credit_reversed'], 700.0)
        db.session.expire_all()
        self.assertEqual(Customer.query.get(self.customer.id).current_balance, 0.0)
        self.assertEqual(self.shop_stock(), 500.0)
        o = OrderHeader.query.get(order.id)
        self.assertEqual((o.status, o.voided_by), ('VOIDED', 'boss'))
        for code, was in before.items():
            self.assertEqual(self.account_balance(code), was, code)
        self.assertEqual(round(sum(e.debit - e.credit for e in GeneralLedgerEntry.query.all()), 2), 0.0)

    def test_statement_shows_the_charge_and_the_cancellation_and_still_reconciles(self):
        order = self.sell(kg=10, payments=[{'payment_method': 'CREDIT', 'amount': 700.0}], customer=self.customer.id)
        self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Entered twice by mistake'})
        st = self.client('boss').get('/api/customers/%d/statement' % self.customer.id).get_json()
        kinds = [e['kind'] for e in st['entries']]
        self.assertEqual(kinds, ['CREDIT SALE', 'SALE CANCELLED'])
        self.assertEqual(st['closing_balance'], 0.0)
        self.assertEqual(st['unreconciled_gap'], 0.0)

    def test_cash_sale_cancel_takes_cash_out_of_the_till_and_cannot_repeat(self):
        order = self.sell(kg=10)
        db.session.expire_all()
        self.assertEqual(TillSession.query.get(self.till['cashier']).expected_cash, 1700.0)
        r = self.client('cashier').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Rang up wrong item'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        db.session.expire_all()
        self.assertEqual(TillSession.query.get(self.till['cashier']).expected_cash, 1000.0)
        again = self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Trying again now'})
        self.assertEqual(again.status_code, 400)
        self.assertIn('already cancelled', again.get_json()['message'])

    def test_staff_cannot_cancel_someone_elses_sale_but_admin_can(self):
        order = self.sell('cashier', kg=5)
        r = self.client('cashier2').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Not my sale but try'})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(OrderHeader.query.get(order.id).status, 'COMPLETED')
        self.assertEqual(self.client('boss').post('/api/pos/orders/%d/void' % order.id,
                                                  json={'reason': 'Owner correction'}).status_code, 200)

    def test_staff_cannot_cancel_after_their_till_closed(self):
        order = self.sell(kg=5)
        till = TillSession.query.get(self.till['cashier'])
        till.status = 'CLOSED'
        db.session.commit()
        r = self.client('cashier').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Too late for me'})
        self.assertEqual(r.status_code, 400)
        r = self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Owner fixes after close'})
        self.assertEqual(r.status_code, 200)
        self.assertIn('already closed', r.get_json()['till_closed_note'])

    def test_a_refunded_sale_cannot_be_cancelled_and_a_cancelled_sale_cannot_be_refunded(self):
        order = self.sell(kg=10)
        db.session.add(SalesRefund(reference='REF-T', order_id=order.id, location_id=self.shop.id, amount=70.0,
                                   payment_method='CASH', reason='test', created_by='boss'))
        db.session.commit()
        self.assertEqual(self.client('boss').post('/api/pos/orders/%d/void' % order.id,
                                                  json={'reason': 'Has a refund already'}).status_code, 400)
        other = self.sell(kg=2)
        self.client('boss').post('/api/pos/orders/%d/void' % other.id, json={'reason': 'Wrong quantity typed'})
        r = self.client('boss').post('/api/pos/orders/%d/refund' % other.id,
                                     json={'amount': 10, 'payment_method': 'CASH', 'reason': 'after void'})
        self.assertEqual(r.status_code, 400)

    def test_reason_is_required(self):
        order = self.sell(kg=1)
        self.assertEqual(self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'x'}).status_code, 400)

    def test_cancelled_sales_drop_out_of_sales_figures_and_aging(self):
        order = self.sell(kg=10, payments=[{'payment_method': 'CREDIT', 'amount': 700.0}], customer=self.customer.id)
        self.client('boss').post('/api/pos/orders/%d/void' % order.id, json={'reason': 'Wrong customer picked'})
        aging = self.client('boss').get('/api/reports/debtor-aging').get_json()
        self.assertEqual(aging['total_owed'], 0.0)
        day = analytics.daily_summary(analytics.today_local(), analytics.today_local(), self.shop.id)
        self.assertEqual(sum(r['net_sales'] for r in day), 0.0)
        self.assertEqual(sum(r['voided_orders'] for r in day), 1)


class SupplierPayablesTests(Base):
    def setUp(self):
        super().setUp()
        self.sup = Supplier(name='Rift Grain', phone='0711223344', location='Nakuru', items_dealing='Maize, bran')
        self.idle = Supplier(name='Idle Vendor', phone='0700000000', location='Eldoret')
        db.session.add_all([self.sup, self.idle])
        db.session.flush()
        po = PurchaseOrderHeader(po_number='PO-1', supplier_id=self.sup.id, status='FULLY_RECEIVED',
                                 location_id=str(self.factory.id))
        db.session.add(po)
        db.session.flush()
        db.session.add(PurchaseOrderLine(po_header_id=po.id, ingredient_id=self.maize.id, qty_ordered=1000, unit_cost=42.0))
        t0 = datetime.utcnow() - timedelta(days=10)
        db.session.add_all([
            SupplierTxn(supplier_id=self.sup.id, po_id=po.id, ref='GRN-1', kind='PURCHASE', amount=42000.0,
                        method='ON_ACCOUNT', created_at=t0, created_by='boss'),
            SupplierTxn(supplier_id=self.sup.id, ref='SPAY-1', kind='PAYMENT', amount=15000.0, method='MPESA',
                        created_at=t0 + timedelta(days=3), created_by='boss')])
        db.session.commit()

    def test_list_has_phone_location_products_and_balance_and_keeps_zero_suppliers(self):
        d = self.client('acct').get('/api/admin/payables').get_json()
        row = next(s for s in d['suppliers'] if s['name'] == 'Rift Grain')
        self.assertEqual((row['phone'], row['location'], row['owed']), ('0711223344', 'Nakuru', 27000.0))
        self.assertIn('Maize', row['products'])
        self.assertEqual(d['total_owed'], 27000.0)
        self.assertIn('Idle Vendor', [s['name'] for s in d['suppliers']])
        owing = self.client('acct').get('/api/admin/payables?owing=1').get_json()
        self.assertEqual([s['name'] for s in owing['suppliers']], ['Rift Grain'])

    def test_statement_runs_a_balance_and_filters_by_date(self):
        st = self.client('boss').get('/api/admin/payables/%d/statement' % self.sup.id).get_json()
        self.assertEqual([e['balance'] for e in st['entries']], [42000.0, 27000.0])
        self.assertEqual((st['total_purchases'], st['total_payments'], st['closing_balance']), (42000.0, 15000.0, 27000.0))
        self.assertEqual(st['phone'], '0711223344')
        later = (datetime.utcnow() - timedelta(days=8)).strftime('%Y-%m-%d')
        part = self.client('boss').get('/api/admin/payables/%d/statement?from=%s' % (self.sup.id, later)).get_json()
        self.assertEqual((part['opening_balance'], part['closing_balance'], len(part['entries'])), (42000.0, 27000.0, 1))

    def test_statement_pdf_and_roles(self):
        r = self.client('boss').get('/api/admin/payables/%d/statement.pdf' % self.sup.id)
        self.assertEqual((r.status_code, r.data[:4]), (200, b'%PDF'))
        self.assertEqual(self.client('cashier').get('/api/admin/payables/%d/statement' % self.sup.id).status_code, 403)
        self.assertEqual(self.client('boss').get('/api/admin/payables/9999/statement').status_code, 404)


class ProductionCostTests(Base):
    def setUp(self):
        super().setUp()
        self.formula = SavedFormula(name='Layers Mash')
        db.session.add(self.formula)
        db.session.flush()
        db.session.add_all([SavedFormulaLine(formula_id=self.formula.id, ingredient_id=self.maize.id, pct=70.0),
                            SavedFormulaLine(formula_id=self.formula.id, ingredient_id=self.soya.id, pct=30.0)])
        db.session.commit()

    def produce(self, **extra):
        body = {'formula_name': 'Layers Mash', 'formula_id': self.formula.id, 'location_id': self.factory.id,
                'output_ingredient_id': self.feed.id, 'planned_output_kg': 100, 'actual_output_kg': 100,
                'inputs': [{'ingredient_id': self.maize.id, 'planned_qty_kg': 70, 'actual_qty_kg': 70},
                           {'ingredient_id': self.soya.id, 'planned_qty_kg': 30, 'actual_qty_kg': 30}]}
        body.update(extra)
        return self.client('boss').post('/api/factory/produce', json=body)

    def test_conversion_cost_is_absorbed_into_the_finished_feed(self):
        r = self.produce(conversion_cost_per_kg=6.0)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        # ingredients: 70*40 + 30*80 = 5200 ; conversion 600 ; output 5800 for 100 kg
        self.assertEqual(r.get_json()['output_cost_per_kg'], 58.0)
        run = ProductionRun.query.one()
        self.assertEqual((run.conversion_cost_total, run.conversion_cost_source), (600.0, 'MANUAL'))
        self.assertEqual(self.account_balance('5380'), -600.0)
        self.assertEqual(round(sum(e.debit - e.credit for e in GeneralLedgerEntry.query.all()), 2), 0.0)
        stock = LocationStock.query.filter_by(location_id=self.factory.id, ingredient_id=self.feed.id).one()
        self.assertEqual(stock.unit_cost_per_kg, 58.0)

    def test_item_default_is_used_when_nothing_is_typed_and_zero_is_allowed(self):
        self.assertEqual(self.client('boss').post('/api/factory/items/%d/manual-cost' % self.feed.id,
                                                  json={'cost_per_kg': 5.0, 'note': 'wages+power'}).status_code, 200)
        r = self.produce()
        self.assertEqual(r.get_json()['conversion_cost_per_kg'], 5.0)
        self.assertEqual(ProductionRun.query.one().conversion_cost_source, 'ITEM_DEFAULT')
        r = self.produce(conversion_cost_per_kg=0)
        self.assertEqual(r.get_json()['conversion_cost_per_kg'], 0.0)

    def test_absurd_or_negative_conversion_cost_is_refused(self):
        self.assertEqual(self.produce(conversion_cost_per_kg=-1).status_code, 400)
        self.assertEqual(self.produce(conversion_cost_per_kg=5000).status_code, 400)
        self.assertEqual(ProductionRun.query.count(), 0)

    def test_manual_cost_only_for_admin_and_overrides_raw_costing_not_the_ledger(self):
        self.assertEqual(self.client('acct').post('/api/factory/items/%d/manual-cost' % self.maize.id,
                                                  json={'cost_per_kg': 55}).status_code, 403)
        self.client('boss').post('/api/factory/items/%d/manual-cost' % self.maize.id, json={'cost_per_kg': 55})
        costs = self.client('boss').get('/api/factory/ingredient-costs?location_id=%d' % self.factory.id).get_json()
        self.assertEqual(costs[str(self.maize.id)], 55.0)
        self.assertEqual(LocationStock.query.filter_by(ingredient_id=self.maize.id).one().unit_cost_per_kg, 40.0)
        self.client('boss').post('/api/factory/items/%d/manual-cost' % self.maize.id, json={'cost_per_kg': None})
        costs = self.client('boss').get('/api/factory/ingredient-costs?location_id=%d' % self.factory.id).get_json()
        self.assertEqual(costs[str(self.maize.id)], 40.0)


class ReportingTests(ProductionCostTests):
    def receipt(self, item, cost, days_ago):
        sup = Supplier.query.first() or Supplier(name='S')
        db.session.add(sup)
        db.session.flush()
        grn = GoodsReceiptNote(grn_number='G-%s' % uuid.uuid4().hex[:6], po_header_id=1, supplier_id=sup.id,
                               received_date=datetime.utcnow() - timedelta(days=days_ago), location_id=self.factory.id)
        db.session.add(grn)
        db.session.flush()
        db.session.add(GoodsReceiptLine(grn_id=grn.id, po_line_id=1, ingredient_id=item.id, qty_received=100,
                                        qty_accepted=100, landed_cost_per_kg=cost))
        db.session.commit()

    def test_repricing_flags_a_feed_when_raw_material_prices_rise(self):
        self.produce(conversion_cost_per_kg=6.0)                # booked cost 58/kg, price 70 -> margin 17%
        self.receipt(self.maize, 40.0, 60)
        self.receipt(self.maize, 52.0, 2)                       # maize +30%
        self.receipt(self.soya, 80.0, 2)
        rep = self.client('acct').get('/api/reports/repricing').get_json()
        p = next(x for x in rep['products'] if x['product'] == 'Layers Mash')
        # 0.7*52 + 0.3*80 = 60.4 ; + conversion 6 = 66.4 ; margin at 70 = 5.1%
        self.assertEqual(p['cost_per_kg_now'], 66.4)
        self.assertEqual(p['status'], 'RAISE_PRICE')
        self.assertLess(p['margin_now_pct'], 15)
        self.assertEqual(p['suggested_price_per_kg'], 79.0)     # 66.4 / 0.85 = 78.1 -> up to 79
        self.assertEqual(p['drivers'][0]['ingredient'], 'Maize')
        self.assertEqual(rep['rising_ingredients'][0]['name'], 'Maize')
        self.assertEqual(rep['rising_ingredients'][0]['change_vs_previous_pct'], 30.0)

    def test_pack_prices_keep_their_discount_in_the_suggestion(self):
        self.produce(conversion_cost_per_kg=6.0)
        self.receipt(self.maize, 52.0, 2)
        self.receipt(self.soya, 80.0, 2)
        db.session.add(ItemPrice(ingredient_id=self.feed.id, pack_kg=70, price=4655.0))   # 66.5/kg = 5% under 70
        db.session.commit()
        p = next(x for x in self.client('acct').get('/api/reports/repricing').get_json()['products'])
        pack = p['packs'][0]
        self.assertEqual(pack['pack_kg'], 70)
        self.assertGreater(pack['suggested_price'], 4655.0)
        self.assertAlmostEqual(pack['suggested_price'] / (p['suggested_price_per_kg'] * 70), 0.95, delta=0.01)

    def test_manual_cost_drives_repricing_before_a_receipt_exists(self):
        self.produce(conversion_cost_per_kg=6.0)
        self.client('boss').post('/api/factory/items/%d/manual-cost' % self.maize.id, json={'cost_per_kg': 60})
        p = self.client('acct').get('/api/reports/repricing').get_json()['products'][0]
        self.assertEqual(p['status'], 'RAISE_PRICE')
        board = {i['name']: i for i in self.client('acct').get('/api/reports/cost-board').get_json()['items']}
        self.assertEqual((board['Maize']['replacement_cost'], board['Maize']['replacement_source']), (60.0, 'MANUAL'))

    def test_formula_cost_trend_follows_batches(self):
        self.produce(conversion_cost_per_kg=6.0)
        self.produce(conversion_cost_per_kg=8.0)
        t = self.client('acct').get('/api/reports/formula-cost-trend').get_json()['formulas'][0]
        self.assertEqual([p['cost_per_kg'] for p in t['points']], [58.0, 60.0])
        self.assertEqual(t['change_since_first_pct'], 3.4)

    def test_debtor_aging_applies_repayments_to_the_oldest_debt_first(self):
        now = datetime.utcnow()
        db.session.add_all([
            CustomerDebtEntry(reference='D1', customer_id=self.customer.id, location_id=self.shop.id, amount=1000.0,
                              note='old', created_by='boss', created_at=now - timedelta(days=100)),
            CustomerDebtEntry(reference='D2', customer_id=self.customer.id, location_id=self.shop.id, amount=500.0,
                              note='mid', created_by='boss', created_at=now - timedelta(days=40)),
            CustomerPayment(reference='P1', customer_id=self.customer.id, location_id=self.shop.id, amount=1200.0,
                            payment_method='CASH', created_by='boss', created_at=now - timedelta(days=5))])
        self.customer.current_balance = 300.0
        db.session.commit()
        a = self.client('acct').get('/api/reports/debtor-aging').get_json()
        row = a['rows'][0]
        self.assertEqual(row['balance'], 300.0)
        self.assertEqual(row['buckets']['90+'], 0.0)
        self.assertEqual(row['buckets']['31-60'], 300.0)         # the 1,000 and 200 of the 500 were cleared first
        self.assertEqual(row['oldest_days'], 40)
        self.assertEqual(row['unitemised'], 0.0)

    def test_daily_summary_matches_sales_and_heals_itself(self):
        self.sell(kg=10)
        self.sell(kg=4, payments=[{'payment_method': 'CREDIT', 'amount': 280.0}], customer=self.customer.id)
        r = self.client('acct').get('/api/reports/daily-summary?location_id=%d' % self.shop.id).get_json()
        t = r['totals']
        self.assertEqual((t['orders'], t['net_sales'], t['cogs'], t['gross_profit'], t['credit_issued']),
                         (2, 980.0, 700.0, 280.0, 280.0))
        self.assertEqual(t['margin_pct'], 28.6)
        self.assertEqual(DailySummary.query.count(), 1)

    def test_outlet_comparison_and_period_compare_run(self):
        self.sell(kg=10)
        o = self.client('acct').get('/api/reports/outlet-comparison?days=7').get_json()
        shop = next(x for x in o['outlets'] if x['outlet'] == 'Kambi Shop')
        self.assertEqual(shop['stock_value'], 24500.0)   # 490 kg left x 50
        self.assertEqual(shop['net_sales'], 700.0)
        pc = self.client('acct').get('/api/reports/period-compare').get_json()
        self.assertEqual(pc['this_week']['net_sales'], 700.0)

    def test_reports_are_owner_only(self):
        for path in ('debtor-aging', 'daily-summary', 'repricing', 'outlet-comparison', 'cost-board', 'formula-cost-trend'):
            self.assertEqual(self.client('cashier').get('/api/reports/' + path).status_code, 403, path)


if __name__ == '__main__':
    unittest.main()
