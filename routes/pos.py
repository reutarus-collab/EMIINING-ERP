import os
from services.idempotency import idempotent
from services.models import ItemPrice
from datetime import datetime, timedelta, time, date
import math
from flask import g
from services.errors import error_response
import uuid
from flask import Blueprint, request, jsonify
from sqlalchemy.exc import IntegrityError
import hashlib
import json
from services.db import db
from services.models import LocationStock, FeedIngredient, Customer, CustomerPayment, CustomerDebtEntry, OrderHeader, OrderLine, PaymentSplit, StockMovement, Location, TillSession, InventoryTransfer, InventoryTransferReceipt, OperatingExpense, TillCashMovement, SalesRefund, SalesRefundLine, IdempotencyKey
from services.pos_service import process_full_pos_checkout
from services.sales_rank import sales_rank
from services.inventory import resolve_location, location_stock, stock_quantity, reserved_quantity, active_till, change_stock, receive_stock
from routes.auth import roles_required, ALL_STAFF, SALES_FLOOR_STAFF
from services import business_hours
from services import receipt as rcpt

pos_bp = Blueprint('pos_bp', __name__)

# Most a non-admin can set as a customer's credit limit, or add as one old-debt entry.
# Admin and accountant are not capped. Override with the STAFF_CREDIT_LIMIT_MAX environment variable.
try:
    STAFF_CREDIT_LIMIT_MAX = float(os.environ.get('STAFF_CREDIT_LIMIT_MAX', '10000'))
except ValueError:
    STAFF_CREDIT_LIMIT_MAX = 10000.0
if not (STAFF_CREDIT_LIMIT_MAX >= 0 and math.isfinite(STAFF_CREDIT_LIMIT_MAX)):
    STAFF_CREDIT_LIMIT_MAX = 10000.0

@pos_bp.route('/api/products/categories', methods=['GET'])
@roles_required(*ALL_STAFF)
def product_categories():
    rows = db.session.query(FeedIngredient.category).filter(FeedIngredient.is_active.isnot(False)).distinct().all()
    return jsonify(sorted({(r[0] or 'Uncategorised') for r in rows}, key=str.lower))


@pos_bp.route('/api/products/search', methods=['GET'])
@roles_required(*ALL_STAFF)
def search_products():
    query = request.args.get('q', '').strip().lower()
    category = request.args.get('category', '').strip()
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    items_query = FeedIngredient.query.filter(FeedIngredient.is_active.isnot(False))
    if category == 'Uncategorised':
        items_query = items_query.filter(db.or_(FeedIngredient.category.is_(None), FeedIngredient.category == ''))
    elif category:
        items_query = items_query.filter(db.func.lower(FeedIngredient.category) == category.lower())
    # Every word typed must appear in the item name or its category ("layer mash", "raw protein").
    for word in query.split():
        like = f"%{word}%"
        items_query = items_query.filter(db.or_(FeedIngredient.name.ilike(like), FeedIngredient.category.ilike(like)))
    items = items_query.all()
    ranked = sales_rank(location.id)
    items.sort(key=lambda item: (-ranked.get(item.id, 0.0), (item.name or '').lower()))
    # One query for this outlet's stock instead of two queries per item.
    stock_by_item = {r.ingredient_id: r for r in LocationStock.query.filter_by(location_id=location.id).all()}
    packs_by_item = {}
    for pr in ItemPrice.query.order_by(ItemPrice.pack_kg).all():
        if (pr.price or 0) > 0:
            packs_by_item.setdefault(pr.ingredient_id, []).append({'pack_kg': pr.pack_kg, 'price': round(pr.price, 2)})
    return jsonify([{
        'id': i.id, 'name': i.name, 'category': i.category or 'Uncategorised',
        'is_service': (i.category or '').strip().lower() == 'milling service',
        'available_stock_kg': max(0.0, ((stock_by_item[i.id].quantity_kg or 0.0) - (stock_by_item[i.id].reserved_quantity_kg or 0.0)) if i.id in stock_by_item else 0.0),
        'bag_size_kg': i.bag_size_kg,
        'retail_price_kg': round(i.retail_price_per_kg or 0, 2),
        'sold_kg_30d': round(ranked.get(i.id, 0.0), 2),
        'priced': (i.retail_price_per_kg or 0) > 0 or bool(packs_by_item.get(i.id)),
        'packs': packs_by_item.get(i.id, [])
    } for i in items])
@pos_bp.route('/api/pos/top-items', methods=['GET'])
@roles_required(*ALL_STAFF)
def top_items():
    """The outlet's best sellers over the last 30 days, each with the pack size it is usually sold in.
    Read-only; drives the one-tap Quick Items grid on the POS screen."""
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    try:
        limit = min(max(int(request.args.get('limit', 12)), 1), 100)
    except (TypeError, ValueError):
        limit = 12
    since = datetime.utcnow() - timedelta(days=30)
    rows = (db.session.query(OrderLine.ingredient_id, OrderLine.unit_type, db.func.count(OrderLine.id).label('n'))
            .join(OrderHeader, OrderHeader.id == OrderLine.order_id)
            .filter(OrderHeader.location_id == location.id, OrderHeader.created_at >= since,
                    OrderHeader.status == 'COMPLETED')
            .group_by(OrderLine.ingredient_id, OrderLine.unit_type).all())
    best = {}      # ingredient -> [total sales count, usual unit_type, that unit's count]
    for ing_id, unit_type, n in rows:
        e = best.setdefault(ing_id, [0, unit_type, 0])
        e[0] += n
        if n > e[2]:
            e[1], e[2] = unit_type, n
    out = []
    volume = sales_rank(location.id)
    for ing_id, (total, unit_type, _) in sorted(best.items(), key=lambda kv: (-volume.get(kv[0], 0.0), -kv[1][0]))[:limit]:
        ut = (unit_type or 'KG').upper()
        pack = 1.0
        if ut.endswith('KG BAG'):
            try:
                pack = float(ut[:-len('KG BAG')])
            except ValueError:
                pack = 1.0
        out.append({'ingredient_id': ing_id, 'pack_kg': pack, 'sales': total,
                    'sales_kg_30d': round(volume.get(ing_id, 0.0), 2)})
    return jsonify(out)


@pos_bp.route('/api/inventory', methods=['GET'])
@roles_required(*ALL_STAFF)
def get_inventory():
    show_cost = g.user.role in ('admin', 'accountant', 'warehouse')
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    out = []
    ranked = sales_rank(location.id)
    items = FeedIngredient.query.filter(db.or_(FeedIngredient.category.is_(None), FeedIngredient.category != 'Milling Service')).all()
    items.sort(key=lambda item: (-ranked.get(item.id, 0.0), (item.name or '').lower()))
    for i in items:
        row = {'id': i.id, 'name': i.name, 'category': i.category,
               'stock_quantity_kg': stock_quantity(location.id, i.id),
               'is_active': i.is_active is not False,
               'sold_kg_30d': round(ranked.get(i.id, 0.0), 2),
               'location_id': location.id, 'location_name': location.name}
        if show_cost:
            row['cost_per_kg'] = i.cost_per_kg
        out.append(row)
    return jsonify(out)

@pos_bp.route('/api/customers', methods=['GET', 'POST'])
@roles_required(*ALL_STAFF)
@idempotent('customer-add')
def manage_customers():
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        name = str(data.get('name', '')).strip()
        phone = str(data.get('phone') or '').strip()[:20]
        loc = str(data.get('location', '') or '').strip()[:100]
        ctype = str(data.get('customer_type', 'RETAIL') or 'RETAIL').strip()[:20]
        if not name or len(name) > 100 or any(ch in (name + phone + loc + ctype) for ch in '<>'):
            return jsonify({'status': 'error', 'message': 'Invalid customer details.'}), 400
        try:
            limit = float(data.get('credit_limit') or 0.0)
        except (TypeError, ValueError):
            limit = -1.0
        if not math.isfinite(limit) or limit < 0:
            return jsonify({'status': 'error', 'message': 'Invalid credit limit.'}), 400
        if g.user.role not in ('admin', 'accountant') and limit > STAFF_CREDIT_LIMIT_MAX:
            return jsonify({'status': 'error', 'message': 'Staff can set a credit limit of up to KSh %s. Ask an admin for more.' % format(STAFF_CREDIT_LIMIT_MAX, ',.0f')}), 400
        try:
            outlet = resolve_location(data.get('location_id'))
        except ValueError as exc:
            return error_response(exc)
        cust = Customer(name=name, phone=phone, location=loc, customer_type=ctype,
                        credit_limit=limit, location_id=outlet.id)
        db.session.add(cust)
        db.session.commit()
        return jsonify({'status': 'success', 'customer_id': cust.id})
    is_owner = g.user.role in ('admin', 'accountant')
    if is_owner and request.args.get('all') == '1':
        # admin credit-limit screen: every customer across every outlet
        q = Customer.query
    else:
        try:
            outlet = resolve_location(request.args.get('location_id'))
        except ValueError:
            return jsonify([])
        q = Customer.query.filter(Customer.location_id == outlet.id)
        if is_owner:
            # owners also see customers not yet assigned to an outlet, so none get lost
            q = Customer.query.filter(db.or_(Customer.location_id == outlet.id, Customer.location_id.is_(None)))
    outlet_names = {l.id: l.name for l in Location.query.all()}
    return jsonify([{'id': c.id, 'name': c.name, 'phone': c.phone or '', 'location': c.location or 'Unknown',
                     'type': c.customer_type, 'balance': float(c.current_balance or 0.0), 'credit_limit': float(c.credit_limit or 0.0),
                     'outlet_id': c.location_id, 'outlet_name': outlet_names.get(c.location_id, 'Unassigned')}
                    for c in q.order_by(db.func.lower(Customer.name)).all()])

@pos_bp.route('/api/customers/<int:customer_id>/add-debt', methods=['POST'])
@roles_required(*ALL_STAFF)
@idempotent('customer-add-debt')
def add_customer_debt(customer_id):
    """Record debt a customer already owed before the system (no sale, no stock, no cash).
    Ledger: Dr Accounts Receivable, Cr Owner's Equity (opening balance)."""
    try:
        data = request.get_json(silent=True) or {}
        amount = round(float(data.get('amount', 0.0)), 2)
        if not math.isfinite(amount) or amount <= 0:
            return jsonify({'status': 'error', 'message': 'Invalid amount.'}), 400
        is_owner = g.user.role in ('admin', 'accountant')
        if not is_owner and amount > STAFF_CREDIT_LIMIT_MAX:
            return jsonify({'status': 'error', 'message': 'Staff can record up to KSh %s per entry. Ask an admin for larger balances.' % format(STAFF_CREDIT_LIMIT_MAX, ',.0f')}), 400
        note = str(data.get('note') or '').strip()
        if len(note) < 3 or len(note) > 200 or any(ch in note for ch in '<>'):
            return jsonify({'status': 'error', 'message': 'Add a short note saying what this old debt is for (3-200 characters).'}), 400
        location = resolve_location(data.get('location_id'))
        cust = Customer.query.filter_by(id=customer_id).with_for_update().first()
        if not cust:
            return jsonify({'status': 'error', 'message': 'Customer not found.'}), 404
        if cust.location_id is not None and cust.location_id != location.id:
            return jsonify({'status': 'error', 'message': 'This customer belongs to another outlet.'}), 400
        cust.current_balance = round((cust.current_balance or 0.0) + amount, 2)
        ref = f"DEBT-{uuid.uuid4().hex[:6].upper()}"
        entry = CustomerDebtEntry(reference=ref, customer_id=cust.id, location_id=location.id,
                                  amount=amount, note=note, created_by=g.user.username)
        db.session.add(entry)
        db.session.flush()
        from services.ledger_service import post_gl_transaction
        post_gl_transaction(ref, [('1300', amount, 0.0), ('3000', 0.0, amount)], 'OPENING_DEBT', entry.id)
        db.session.commit()
        return jsonify({'status': 'success', 'reference': ref, 'new_balance': cust.current_balance})
    except Exception as e:
        db.session.rollback()
        return error_response(e)


@pos_bp.route('/api/customers/<int:customer_id>/debt', methods=['GET'])
@roles_required(*ALL_STAFF)
def customer_debt_statement(customer_id):
    """What this customer owes and why: old-balance entries, credit sales, repayments, newest first."""
    cust = db.session.get(Customer, customer_id)
    if not cust:
        return jsonify(status='error', message='Customer not found.'), 404
    if g.user.role not in ('admin', 'accountant') and cust.location_id != getattr(g.user, 'location_id', None):
        return jsonify(status='error', message='This customer belongs to another outlet.'), 403
    events = []
    for e in CustomerDebtEntry.query.filter_by(customer_id=cust.id).all():
        events.append(dict(date=e.created_at, kind='OLD DEBT', ref=e.reference, amount=e.amount, note=e.note, by=e.created_by))
    for o in OrderHeader.query.filter(OrderHeader.customer_id == cust.id, OrderHeader.credit_amount > 0).all():
        events.append(dict(date=o.created_at, kind='CREDIT SALE', ref=o.sale_id, amount=o.credit_amount, note='', by=''))
        if o.status == 'VOIDED':
            events.append(dict(date=o.voided_at or o.created_at, kind='SALE CANCELLED', ref=o.void_reference or o.sale_id,
                               amount=-(o.credit_amount or 0.0), note=o.void_reason or '', by=o.voided_by or ''))
    for pmt in CustomerPayment.query.filter_by(customer_id=cust.id).all():
        events.append(dict(date=pmt.created_at, kind='REPAYMENT', ref=pmt.reference, amount=-pmt.amount, note=pmt.payment_method, by=pmt.created_by))
    events.sort(key=lambda x: x['date'] or datetime.min, reverse=True)
    limit, bal = float(cust.credit_limit or 0.0), float(cust.current_balance or 0.0)
    last_pay = next((x['date'] for x in events if x['kind'] == 'REPAYMENT'), None)
    return jsonify(status='success', id=cust.id, name=cust.name, phone=cust.phone or '', balance=round(bal, 2),
                   credit_limit=round(limit, 2), available_credit=round(limit - bal, 2),
                   last_payment=last_pay.strftime('%Y-%m-%d') if last_pay else '',
                   entries=[dict(date=x['date'].strftime('%Y-%m-%d %H:%M') if x['date'] else '', kind=x['kind'], ref=x['ref'],
                                 amount=round(x['amount'], 2), note=x['note'], by=x['by']) for x in events[:300]])


# ---------------------------------------------------------------------------------------------
# Customer statement (bank-statement style), purchases history, and a shareable PDF.
# Read-only: nothing here moves money or stock. Visible to every staff role, same outlet rule
# as the debt screen (non-owners see only their own outlet's customers).
# ---------------------------------------------------------------------------------------------
def _eat(dt):
    """Stored timestamps are UTC; staff read Kenya time (UTC+3)."""
    return dt + timedelta(hours=3) if dt else None


def _line_kg(unit_type, qty):
    """'70KG BAG' x2 -> 140 kg; 'KG' / 'KG SERVICE' x25 -> 25 kg."""
    import re
    m = re.match(r'^\s*([0-9]*\.?[0-9]+)\s*KG\s*BAG', str(unit_type or '').upper())
    return round((qty or 0.0) * (float(m.group(1)) if m else 1.0), 3)


def _items_by_order(order_ids):
    """{order_id: [ {name, unit, qty, kg, amount}, ... ]} in one query, not one per sale."""
    out = {}
    if not order_ids:
        return out
    names = {i.id: i.name for i in FeedIngredient.query.all()}
    for ln in OrderLine.query.filter(OrderLine.order_id.in_(order_ids)).order_by(OrderLine.id).all():
        out.setdefault(ln.order_id, []).append({
            'name': names.get(ln.ingredient_id, 'Item #%s' % ln.ingredient_id),
            'unit': ln.unit_type or 'KG', 'qty': round(ln.qty_entered or 0.0, 3),
            'kg': _line_kg(ln.unit_type, ln.qty_entered), 'amount': round(ln.subtotal or 0.0, 2)})
    return out


def _fmt_item(it):
    unit = it['unit']
    if unit.endswith('BAG'):
        return '%s x %g (%s)' % (it['name'], it['qty'], unit.lower())
    return '%s %g kg' % (it['name'], it['kg'])


def _viewable_customer(customer_id):
    """(customer, None) or (None, error response) using the same outlet rule as the debt screen."""
    cust = db.session.get(Customer, customer_id)
    if not cust:
        return None, (jsonify(status='error', message='Customer not found.'), 404)
    if g.user.role not in ('admin', 'accountant') and cust.location_id != getattr(g.user, 'location_id', None):
        return None, (jsonify(status='error', message='This customer belongs to another outlet.'), 403)
    return cust, None


def _parse_day(text):
    try:
        return datetime.strptime(str(text or '')[:10], '%Y-%m-%d').date() if text else None
    except ValueError:
        raise ValueError('Dates must look like 2026-11-30.')


def _build_statement(cust, d_from=None, d_to=None):
    """Chronological ledger with a running balance, like a bank statement.
    Charges (old debt, credit sales) raise the balance; repayments lower it. If the stored balance
    does not equal the sum of recorded entries, the gap is shown as a first line so the statement
    always ends on the balance the till uses."""
    raw = []
    for e in CustomerDebtEntry.query.filter_by(customer_id=cust.id).all():
        raw.append(dict(at=e.created_at, kind='OLD DEBT', ref=e.reference, debit=e.amount or 0.0, credit=0.0,
                        desc=(e.note or 'Balance from before the system'), by=e.created_by or '', order_id=None))
    credit_orders = OrderHeader.query.filter(OrderHeader.customer_id == cust.id, OrderHeader.credit_amount > 0).all()
    items = _items_by_order([o.id for o in credit_orders])
    for o in credit_orders:
        lines = items.get(o.id, [])
        desc = 'Credit sale: ' + ', '.join(_fmt_item(i) for i in lines) if lines else 'Credit sale'
        raw.append(dict(at=o.created_at, kind='CREDIT SALE', ref=o.sale_id or '', debit=o.credit_amount or 0.0,
                        credit=0.0, desc=desc, by='', order_id=o.id))
        if o.status == 'VOIDED':
            raw.append(dict(at=o.voided_at or o.created_at, kind='SALE CANCELLED', ref=o.void_reference or (o.sale_id or ''),
                            debit=0.0, credit=o.credit_amount or 0.0,
                            desc='Sale %s cancelled: %s' % (o.sale_id or o.id, o.void_reason or 'entered in error'),
                            by=o.voided_by or '', order_id=o.id))
    for p in CustomerPayment.query.filter_by(customer_id=cust.id).all():
        raw.append(dict(at=p.created_at, kind='REPAYMENT', ref=p.reference, debit=0.0, credit=p.amount or 0.0,
                        desc='Payment received (%s)' % (p.payment_method or '').title().replace('Mpesa', 'M-Pesa'),
                        by=p.created_by or '', order_id=None))
    raw.sort(key=lambda r: (r['at'] or datetime.min, 0 if r['credit'] == 0 else 1, r['ref']))

    stored = round(float(cust.current_balance or 0.0), 2)
    recorded = round(sum(r['debit'] - r['credit'] for r in raw), 2)
    bf = round(stored - recorded, 2)
    running = bf
    rows = []
    for r in raw:
        running = round(running + r['debit'] - r['credit'], 2)
        r['balance'] = running
        r['day'] = _eat(r['at']).date() if r['at'] else None
        rows.append(r)

    opening = bf
    if d_from:
        opening = bf
        for r in rows:
            if r['day'] and r['day'] < d_from:
                opening = r['balance']
    shown = [r for r in rows if (not d_from or (r['day'] and r['day'] >= d_from))
             and (not d_to or (r['day'] and r['day'] <= d_to))]
    closing = shown[-1]['balance'] if shown else opening
    if d_to and not shown:
        closing = opening
    return dict(rows=shown, opening=round(opening, 2), closing=round(closing, 2),
                brought_forward_gap=bf, stored_balance=stored,
                total_charges=round(sum(r['debit'] for r in shown), 2),
                total_payments=round(sum(r['credit'] for r in shown), 2))


def _statement_payload(cust, d_from, d_to):
    st = _build_statement(cust, d_from, d_to)
    limit, bal = float(cust.credit_limit or 0.0), st['stored_balance']
    return dict(
        status='success', id=cust.id, name=cust.name, phone=cust.phone or '', outlet_id=cust.location_id,
        balance=round(bal, 2), credit_limit=round(limit, 2), available_credit=round(limit - bal, 2),
        period_from=d_from.isoformat() if d_from else '', period_to=d_to.isoformat() if d_to else '',
        opening_balance=st['opening'], closing_balance=st['closing'],
        total_charges=st['total_charges'], total_payments=st['total_payments'],
        unreconciled_gap=st['brought_forward_gap'],
        entries=[dict(date=_eat(r['at']).strftime('%Y-%m-%d %H:%M') if r['at'] else '', kind=r['kind'], ref=r['ref'],
                      description=r['desc'], debit=round(r['debit'], 2), credit=round(r['credit'], 2),
                      balance=r['balance'], by=r['by']) for r in st['rows']])


@pos_bp.route('/api/customers/<int:customer_id>/statement', methods=['GET'])
@roles_required(*ALL_STAFF)
def customer_statement(customer_id):
    cust, err = _viewable_customer(customer_id)
    if err:
        return err
    try:
        d_from, d_to = _parse_day(request.args.get('from')), _parse_day(request.args.get('to'))
    except ValueError as exc:
        return error_response(exc)
    return jsonify(_statement_payload(cust, d_from, d_to))


@pos_bp.route('/api/customers/<int:customer_id>/statement.pdf', methods=['GET'])
@roles_required(*ALL_STAFF)
def customer_statement_pdf(customer_id):
    """Shareable account statement: dated lines, running balance, closing balance."""
    import io
    import re
    from flask import Response
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    cust, err = _viewable_customer(customer_id)
    if err:
        return err
    try:
        d_from, d_to = _parse_day(request.args.get('from')), _parse_day(request.args.get('to'))
    except ValueError as exc:
        return error_response(exc)
    data = _statement_payload(cust, d_from, d_to)
    now_eat = _eat(datetime.utcnow())

    def money(v):
        return '{:,.2f}'.format(v)

    def esc(s):
        return str(s or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    styles = getSampleStyleSheet()
    title = ParagraphStyle('t', parent=styles['Title'], fontSize=20, spaceAfter=0, alignment=0)
    sub = ParagraphStyle('s', parent=styles['Normal'], textColor=colors.HexColor('#555555'), fontSize=9)
    cell = ParagraphStyle('c', parent=styles['Normal'], fontSize=8.5, leading=10.5)
    norm = ParagraphStyle('n', parent=styles['Normal'], fontSize=10, leading=13)
    period = ('%s to %s' % (d_from or 'start', d_to or now_eat.date().isoformat())) if (d_from or d_to) else 'All activity'

    head = Table([[Paragraph('EMINING FEEDS', title), Paragraph('<b>ACCOUNT STATEMENT</b>', ParagraphStyle(
        'r', parent=norm, alignment=2, fontSize=13))],
        [Paragraph('Emining, Baringo, Kenya', sub), Paragraph('Statement date: %s' % now_eat.strftime('%d %b %Y'),
                                                             ParagraphStyle('r2', parent=sub, alignment=2))]],
        colWidths=[(A4[0] - 36 * mm) * 0.55, (A4[0] - 36 * mm) * 0.45])
    head.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'BOTTOM'), ('LINEBELOW', (0, 1), (-1, 1), 1, colors.HexColor('#1f6f3f')),
                              ('BOTTOMPADDING', (0, 1), (-1, 1), 6)]))
    who = Paragraph('<b>%s</b><br/>%s<br/>Period: %s' % (esc(cust.name), esc(cust.phone or 'No phone on file'), esc(period)), norm)
    summary = Table([
        ['Opening balance', money(data['opening_balance'])],
        ['Charges (credit sales, old debt)', money(data['total_charges'])],
        ['Payments received', money(data['total_payments'])],
        ['Closing balance', money(data['closing_balance'])]],
        colWidths=[52 * mm, 30 * mm])
    summary.setStyle(TableStyle([('FONTSIZE', (0, 0), (-1, -1), 9), ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                                 ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
                                 ('LINEABOVE', (0, -1), (-1, -1), 0.8, colors.black),
                                 ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f2f6f3'))]))
    top = Table([[who, summary]], colWidths=[(A4[0] - 36 * mm) - 84 * mm, 84 * mm])
    top.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))

    rows = [['Date', 'Ref', 'Description', 'Charge (KSh)', 'Paid (KSh)', 'Balance (KSh)']]
    rows.append(['', '', Paragraph('<b>Opening balance</b>', cell), '', '', money(data['opening_balance'])])
    for e in data['entries']:
        rows.append([e['date'][:10], Paragraph(esc(e['ref']), cell), Paragraph(esc(e['description']), cell),
                     money(e['debit']) if e['debit'] else '', money(e['credit']) if e['credit'] else '', money(e['balance'])])
    rows.append(['', '', Paragraph('<b>Closing balance</b>', cell), money(data['total_charges']),
                 money(data['total_payments']), money(data['closing_balance'])])
    usable = A4[0] - 36 * mm
    widths = [20 * mm, 24 * mm, usable - (20 + 24 + 27 + 27 + 29) * mm, 27 * mm, 27 * mm, 29 * mm]
    table = Table(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1f6f3f')), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 8.5),
        ('ALIGN', (3, 0), (-1, -1), 'RIGHT'), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.white, colors.HexColor('#f7f9f8')]),
        ('LINEBELOW', (0, 0), (-1, -1), 0.3, colors.HexColor('#d0d7d2')),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f2f6f3')), ('FONTNAME', (3, -1), (-1, -1), 'Helvetica-Bold'),
        ('TOPPADDING', (0, 0), (-1, -1), 4), ('BOTTOMPADDING', (0, 0), (-1, -1), 4)]))

    notes = [Paragraph('<b>Amount now due: KSh %s</b> &nbsp;|&nbsp; Credit limit: KSh %s &nbsp;|&nbsp; Available credit: KSh %s'
                       % (money(data['balance']), money(data['credit_limit']), money(data['available_credit'])), norm)]
    if abs(data['unreconciled_gap']) >= 0.01:
        notes.append(Paragraph('Note: the balance includes KSh %s that is not itemised below (recorded before this statement '
                               'format). Please ask us for the details.' % money(data['unreconciled_gap']), sub))
    notes.append(Paragraph('Thank you for your business. Pay by M-Pesa, bank or cash and quote this statement.', sub))

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=14 * mm,
                            bottomMargin=14 * mm, title='Statement - %s' % cust.name)
    doc.build([head, Spacer(1, 6 * mm), top, Spacer(1, 6 * mm), table, Spacer(1, 6 * mm)] + notes)
    safe = re.sub(r'[^A-Za-z0-9]+', '_', cust.name or 'customer').strip('_') or 'customer'
    return Response(buf.getvalue(), mimetype='application/pdf', headers={
        'Content-Disposition': 'inline; filename=Emining_Statement_%s_%s.pdf' % (safe, now_eat.strftime('%Y-%m-%d'))})


@pos_bp.route('/api/customers/<int:customer_id>/purchases', methods=['GET'])
@roles_required(*ALL_STAFF)
def customer_purchases(customer_id):
    """Everything this customer bought (cash and credit), with items, newest first."""
    cust, err = _viewable_customer(customer_id)
    if err:
        return err
    try:
        d_from, d_to = _parse_day(request.args.get('from')), _parse_day(request.args.get('to'))
    except ValueError as exc:
        return error_response(exc)
    try:
        limit = max(1, min(int(request.args.get('limit', 50)), 200))
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        return error_response(ValueError('limit and offset must be whole numbers.'))
    q = OrderHeader.query.filter(OrderHeader.customer_id == cust.id, OrderHeader.status == 'COMPLETED')
    if d_from:
        q = q.filter(OrderHeader.created_at >= datetime.combine(d_from, time.min) - timedelta(hours=3))
    if d_to:
        q = q.filter(OrderHeader.created_at < datetime.combine(d_to + timedelta(days=1), time.min) - timedelta(hours=3))
    total_orders = q.count()
    page = q.order_by(OrderHeader.created_at.desc(), OrderHeader.id.desc()).limit(limit).offset(offset).all()
    items = _items_by_order([o.id for o in page])
    # Totals and top items cover the whole period, not just this page.
    all_orders = q.all()
    all_items = _items_by_order([o.id for o in all_orders])
    by_item = {}
    for o in all_orders:
        for it in all_items.get(o.id, []):
            row = by_item.setdefault(it['name'], {'name': it['name'], 'kg': 0.0, 'amount': 0.0})
            row['kg'] = round(row['kg'] + it['kg'], 3)
            row['amount'] = round(row['amount'] + it['amount'], 2)
    top = sorted(by_item.values(), key=lambda r: r['amount'], reverse=True)[:5]
    return jsonify(
        status='success', id=cust.id, name=cust.name, total_orders=total_orders,
        total_spent=round(sum(o.total_amount or 0.0 for o in all_orders), 2),
        total_on_credit=round(sum(o.credit_amount or 0.0 for o in all_orders), 2),
        top_items=top, limit=limit, offset=offset,
        sales=[dict(date=_eat(o.created_at).strftime('%Y-%m-%d %H:%M') if o.created_at else '', sale_id=o.sale_id,
                    total=round(o.total_amount or 0.0, 2), discount=round(o.discount_amount or 0.0, 2),
                    paid=round(o.paid_amount or 0.0, 2), credit=round(o.credit_amount or 0.0, 2),
                    items=items.get(o.id, [])) for o in page])


@pos_bp.route('/api/customers/debt-entries', methods=['GET'])
@roles_required('admin', 'accountant')
def list_customer_debt_entries():
    names = {c.id: c.name for c in Customer.query.all()}
    outlets = {l.id: l.name for l in Location.query.all()}
    rows = CustomerDebtEntry.query.order_by(CustomerDebtEntry.id.desc()).limit(200).all()
    return jsonify([{'reference': r.reference, 'customer': names.get(r.customer_id, '?'),
                     'outlet': outlets.get(r.location_id, '?'), 'amount': r.amount, 'note': r.note,
                     'created_by': r.created_by, 'created_at': r.created_at.isoformat()} for r in rows])


@pos_bp.route('/api/customers/<int:customer_id>/repay', methods=['POST'])
@roles_required('admin', 'accountant', 'sales', 'warehouse', 'factory')
@idempotent('customer-repay')
def repay_customer_debt(customer_id):
    try:
        data = request.get_json(silent=True) or {}
        amount = round(float(data.get('amount', 0.0)), 2)
        if not math.isfinite(amount) or amount <= 0:
            return jsonify({'status': 'error', 'message': 'Invalid amount.'}), 400
        method = str(data.get('payment_method') or '').strip().upper()
        if method not in ('CASH', 'MPESA', 'BANK'):
            return jsonify({'status': 'error', 'message': 'Choose CASH, MPESA, or BANK.'}), 400
        business_hours.require_open_for(g.user)
        location = resolve_location(data.get('location_id'))
        cust = db.session.get(Customer, customer_id)
        if not cust:
            return jsonify({'status': 'error', 'message': 'Customer not found.'}), 404
        if cust.location_id is not None and cust.location_id != location.id:
            return jsonify({'status': 'error', 'message': 'This customer belongs to another outlet.'}), 400
        owed = round(cust.current_balance or 0.0, 2)
        if owed <= 0:
            return jsonify({'status': 'error', 'message': 'This customer owes nothing.'}), 400
        if amount > owed + 0.01:
            return jsonify({'status': 'error', 'message': 'Repayment of KSh %.2f is more than the KSh %.2f owed.' % (amount, owed)}), 400
        amount = min(amount, owed)
        cust.current_balance = round(owed - amount, 2)
        ref = f"PAY-{uuid.uuid4().hex[:6].upper()}"
        till = None
        if method == 'CASH':
            till = active_till(location.id, g.user.username, lock=True)
            if not till:
                raise ValueError('Open your outlet till before accepting a cash repayment.')
            till.expected_cash = round((till.expected_cash or 0.0) + amount, 2)
        payment = CustomerPayment(reference=ref, customer_id=cust.id, location_id=location.id,
                                  till_session_id=till.id if till else None, amount=amount,
                                  payment_method=method, created_by=g.user.username)
        db.session.add(payment)
        db.session.flush()
        from services.ledger_service import post_gl_transaction
        payment_account = {'CASH': '1000', 'MPESA': '1010', 'BANK': '1020'}[method]
        post_gl_transaction(ref, [(payment_account, amount, 0.0), ('1300', 0.0, amount)], 'DEBT_REPAYMENT', payment.id)
        db.session.commit()
        return jsonify({'status': 'success', 'reference': ref, 'new_balance': cust.current_balance})
    except Exception as e:
        db.session.rollback()
        return error_response(e)
@pos_bp.route('/api/pos/checkout', methods=['POST'])
@roles_required(*ALL_STAFF)
def checkout():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(status='error', message='Invalid checkout request.'), 400
    key = (request.headers.get('Idempotency-Key') or '').strip()
    try:
        parsed_key = uuid.UUID(key)
        key = str(parsed_key)
    except (ValueError, TypeError, AttributeError):
        return jsonify(status='error', message='A valid Idempotency-Key UUID is required.'), 400
    request_hash = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
    try:
        location = resolve_location(data.get('location_id'))
        existing = IdempotencyKey.query.filter_by(key=key).first()
        if not existing:
            business_hours.require_open_for(g.user)       # a replay of an already-posted sale is always allowed
        if existing:
            if existing.created_by != g.user.username or existing.location_id != location.id:
                return jsonify(status='error', message='This checkout key belongs to a different cashier or outlet.'), 409
            if existing.request_hash != request_hash:
                return jsonify(status='error', message='This idempotency key was already used for a different checkout.'), 409
            return jsonify(status='success', data=existing.response_json, already_processed=True)
        till = active_till(location.id, g.user.username, lock=True)
        if not till:
            raise ValueError('Open a till session for this outlet before completing a sale.')
        data['location_id'] = location.id
        data['location_name'] = location.name
        data['cashier_name'] = g.user.username
        data['till_session_id'] = till.id
        result = process_full_pos_checkout(data, idempotency_key=key, request_hash=request_hash,
                                           created_by=g.user.username)
        return jsonify(status='success', data=result)
    except IntegrityError:
        db.session.rollback()
        existing = IdempotencyKey.query.filter_by(key=key).first()
        if (existing and existing.request_hash == request_hash
                and existing.created_by == g.user.username and existing.location_id == location.id):
            return jsonify(status='success', data=existing.response_json, already_processed=True)
        return jsonify(status='error', message='Checkout conflicted with another request. Retry with the same key.'), 409
    except Exception as e:
        db.session.rollback()
        return error_response(e)

@pos_bp.route('/api/till/current')
@roles_required(*ALL_STAFF)
def till_current():
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    till = active_till(location.id, g.user.username)
    auto = (TillSession.query.filter_by(location_id=location.id, cashier_name=g.user.username, status='AUTO_CLOSED')
            .order_by(TillSession.id.desc()).first()) if not till else None
    return jsonify(location_id=location.id, location_name=location.name,
                   session={'id': till.id, 'opening_cash': till.opening_cash,
                            'expected_cash': till.expected_cash, 'opened_at': till.opened_at.isoformat()}
                   if till else None,
                   trading_hours={'open_hour': business_hours.open_hour(), 'close_hour': business_hours.close_hour(),
                                  'text': business_hours.window_text(),
                                  'enforced': business_hours.enforced() and g.user.role not in business_hours.OWNER_ROLES,
                                  'open_now': business_hours.is_open_now()},
                   auto_closed={'id': auto.id, 'expected_cash': round(auto.expected_cash or 0.0, 2),
                                'closed_at': auto.closed_at.isoformat() if auto.closed_at else ''} if auto else None)

@pos_bp.route('/api/till/open', methods=['POST'])
@roles_required(*ALL_STAFF)
def till_open():
    data = request.get_json(silent=True) or {}
    try:
        business_hours.require_open_for(g.user)
        location = resolve_location(data.get('location_id'))
        opening = float(data.get('opening_cash', 0))
        if not math.isfinite(opening) or opening < 0:
            raise ValueError('Opening cash must be zero or more.')
        if active_till(location.id, g.user.username):
            raise ValueError('You already have an open till at this outlet.')
        till = TillSession(location_id=location.id, cashier_name=g.user.username,
                           opening_cash=opening, expected_cash=opening, status='OPEN',
                           open_key=f'{location.id}:{g.user.username}')
        db.session.add(till)
        db.session.commit()
        return jsonify(status='success', session_id=till.id, location_name=location.name)
    except Exception as exc:
        db.session.rollback()
        if isinstance(exc, IntegrityError):
            return jsonify(status='error', message='A till was opened for you at this outlet in another request. Refresh the till status.'), 409
        return error_response(exc)

@pos_bp.route('/api/till/close', methods=['POST'])
@roles_required(*ALL_STAFF)
def till_close():
    data = request.get_json(silent=True) or {}
    try:
        location = resolve_location(data.get('location_id'))
        till = active_till(location.id, g.user.username, lock=True)
        if not till:
            raise ValueError('There is no open till session to close.')
        counted = float(data.get('counted_cash'))
        if not math.isfinite(counted) or counted < 0:
            raise ValueError('Counted cash must be zero or more.')
        from datetime import datetime
        variance = round(counted - (till.expected_cash or 0.0), 2)
        till.status = 'CLOSED'
        till.open_key = None
        till.closed_at = datetime.utcnow()
        till.counted_cash = round(counted, 2)
        till.cash_variance = variance
        if abs(variance) >= 0.01:
            from services.ledger_service import post_gl_transaction
            ref = f'TILL-{till.id}-CLOSE'
            if variance > 0:
                post_gl_transaction(ref, [('1000', variance, 0.0), ('5200', 0.0, variance)], 'TILL_OVER_SHORT', till.id)
            else:
                post_gl_transaction(ref, [('5100', abs(variance), 0.0), ('1000', 0.0, abs(variance))], 'TILL_OVER_SHORT', till.id)
        db.session.commit()
        return jsonify(status='success', expected_cash=round(till.expected_cash, 2),
                       counted_cash=round(counted, 2), variance=variance)
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/till/cash-movements', methods=['GET', 'POST'])
@roles_required('admin', 'accountant', 'sales', 'warehouse', 'factory')
@idempotent('till-cash')
def till_cash_movements():
    if request.method == 'GET':
        try:
            location = resolve_location(request.args.get('location_id'))
        except ValueError as exc:
            return error_response(exc)
        rows = (TillCashMovement.query.join(TillSession)
                .filter(TillSession.location_id == location.id)
                .order_by(TillCashMovement.created_at.desc()).limit(50).all())
        return jsonify(movements=[{'reference': m.reference, 'type': m.movement_type,
                                   'amount': m.amount, 'reason': m.reason,
                                   'created_by': m.created_by,
                                   'created_at': m.created_at.strftime('%Y-%m-%d %H:%M') if m.created_at else ''}
                                  for m in rows])
    data = request.get_json(silent=True) or {}
    try:
        business_hours.require_open_for(g.user)
        location = resolve_location(data.get('location_id'))
        movement_type = str(data.get('movement_type') or '').strip().upper()
        amount = round(float(data.get('amount')), 2)
        reason = str(data.get('reason') or '').strip()
        if movement_type not in ('PAID_IN', 'PAID_OUT', 'MPESA_DEPOSIT'):
            raise ValueError('Choose remove from counter, deposit to M-Pesa, or add float.')
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError('Cash movement amount must be above zero.')
        if len(reason) < 4 or len(reason) > 200 or any(ch in reason for ch in '<>'):
            raise ValueError('Enter a valid reason (4–200 characters).')
        till = active_till(location.id, g.user.username, lock=True)
        if not till:
            raise ValueError('Open your outlet till before recording a cash movement.')
        if movement_type in ('PAID_OUT', 'MPESA_DEPOSIT') and amount > (till.expected_cash or 0.0) + 0.001:
            raise ValueError('That is more than the expected cash in the till.')
        ref = 'TILL-' + uuid.uuid4().hex[:10].upper()
        db.session.add(TillCashMovement(reference=ref, till_session_id=till.id,
                                        movement_type=movement_type, amount=amount,
                                        reason=reason, created_by=g.user.username))
        sign = 1 if movement_type == 'PAID_IN' else -1
        till.expected_cash = round((till.expected_cash or 0.0) + sign * amount, 2)
        from services.ledger_service import post_gl_transaction
        if movement_type == 'PAID_IN':
            legs = [('1000', amount, 0.0), ('1100', 0.0, amount)]
        elif movement_type == 'MPESA_DEPOSIT':
            # cash leaves the till and lands in the M-Pesa account
            legs = [('1010', amount, 0.0), ('1000', 0.0, amount)]
        else:
            legs = [('1100', amount, 0.0), ('1000', 0.0, amount)]
        post_gl_transaction(ref, legs, 'TILL_CASH_MOVEMENT', till.id)
        db.session.commit()
        return jsonify(status='success', reference=ref, expected_cash=till.expected_cash), 201
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/pos/orders/<int:order_id>/refund', methods=['POST'])
@roles_required('admin', 'accountant', 'sales')
@idempotent('sale-refund')
def refund_sale(order_id):
    data = request.get_json(silent=True) or {}
    try:
        order = db.session.get(OrderHeader, order_id)
        if not order:
            return jsonify(status='error', message='Sale not found.'), 404
        if order.status != 'COMPLETED':
            raise ValueError('This sale was cancelled. It cannot be refunded.')
        location = resolve_location(order.location_id if g.user.role in ('admin', 'accountant') else None)
        if location.id != order.location_id:
            raise ValueError('This sale belongs to another outlet.')
        amount = round(float(data.get('amount')), 2)
        method = str(data.get('payment_method') or '').strip().upper()
        reason = str(data.get('reason') or '').strip()
        if method not in ('CASH', 'MPESA', 'BANK'):
            raise ValueError('Choose a valid refund method.')
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError('Refund amount must be above zero.')
        if len(reason) < 4 or len(reason) > 200 or any(ch in reason for ch in '<>'):
            raise ValueError('Enter a refund reason (4–200 characters).')
        returned_items = data.get('returned_items') or []
        if not isinstance(returned_items, list):
            raise ValueError('Returned stock must be a list of sale lines and quantities.')
        order_lines = {line.id: line for line in OrderLine.query.filter_by(order_id=order.id).all()}
        return_rows = []
        seen_line_ids = set()
        for returned in returned_items:
            if not isinstance(returned, dict):
                raise ValueError('Each returned-stock entry must include a sale line and quantity.')
            line_id = int(returned.get('order_line_id'))
            quantity = float(returned.get('quantity_kg'))
            line = order_lines.get(line_id)
            if not line or line_id in seen_line_ids or not math.isfinite(quantity) or quantity <= 0:
                raise ValueError('Choose a valid sale line and positive returned quantity.')
            seen_line_ids.add(line_id)
            unit_type = str(line.unit_type or 'KG').upper()
            bag_size = float(unit_type.split('KG BAG')[0]) if 'KG BAG' in unit_type else 1.0
            sold_kg = (line.qty_entered or 0.0) * bag_size
            previous_kg = db.session.query(db.func.sum(SalesRefundLine.quantity_kg)).join(
                SalesRefund, SalesRefund.id == SalesRefundLine.refund_id).filter(
                    SalesRefund.order_id == order.id, SalesRefundLine.order_line_id == line_id).scalar() or 0.0
            if quantity > sold_kg - previous_kg + 0.000001:
                raise ValueError('Returned quantity exceeds the unreturned quantity sold for that line.')
            ingredient = db.session.get(FeedIngredient, line.ingredient_id)
            if not ingredient:
                raise ValueError('A returned item no longer exists in inventory.')
            balance = location_stock(location.id, ingredient.id, lock=True)
            return_rows.append((line, ingredient, quantity,
                                line.unit_cost_per_kg or balance.unit_cost_per_kg or 0.0))
        original = PaymentSplit.query.filter_by(order_id=order.id, payment_method=method).all()
        original_amount = sum(p.amount or 0.0 for p in original)
        if method == 'CASH':
            original_amount = max(0.0, original_amount - (order.change_due or 0.0))
        already_method = sum(r.amount or 0.0 for r in SalesRefund.query.filter_by(order_id=order.id, payment_method=method).all())
        already_total = sum(r.amount or 0.0 for r in SalesRefund.query.filter_by(order_id=order.id).all())
        net_paid = max(0.0, (order.paid_amount or 0.0) - (order.change_due or 0.0))
        if amount > original_amount - already_method + 0.001 or amount > net_paid - already_total + 0.001:
            raise ValueError('Refund exceeds the amount this sale received by that payment method.')
        till = None
        if method == 'CASH':
            till = active_till(location.id, g.user.username, lock=True)
            if not till:
                raise ValueError('Open your outlet till before issuing a cash refund.')
            if amount > (till.expected_cash or 0.0) + 0.001:
                raise ValueError('Cash refund exceeds the expected cash available in this till.')
        ref = 'REF-' + uuid.uuid4().hex[:10].upper()
        refund = SalesRefund(reference=ref, order_id=order.id, location_id=location.id,
                             till_session_id=till.id if till else None, amount=amount,
                             payment_method=method, reason=reason, created_by=g.user.username)
        db.session.add(refund)
        db.session.flush()
        if till:
            till.expected_cash = round((till.expected_cash or 0.0) - amount, 2)
        from services.ledger_service import post_gl_transaction
        payment_account = {'CASH': '1000', 'MPESA': '1010', 'BANK': '1020'}[method]
        post_gl_transaction(ref, [('4100', amount, 0.0), (payment_account, 0.0, amount)], 'SALES_REFUND', order.id)
        return_value = 0.0
        for line, ingredient, quantity, unit_cost in return_rows:
            receive_stock(location.id, ingredient, quantity, unit_cost, 'SALES_RETURN', ref,
                          f'Returned from sale {order.sale_id or order.id}')
            db.session.add(SalesRefundLine(refund_id=refund.id, order_line_id=line.id,
                                           ingredient_id=ingredient.id, quantity_kg=quantity,
                                           unit_cost_per_kg=unit_cost))
            return_value += quantity * unit_cost
        return_value = round(return_value, 2)
        if return_value > 0:
            post_gl_transaction(ref, [('1200', return_value, 0.0), ('5000', 0.0, return_value)], 'SALES_RETURN', order.id)
        db.session.commit()
        return jsonify(status='success', reference=ref,
                       restocked_kg=round(sum(row[2] for row in return_rows), 3),
                       restocked_cost=round(return_value, 2)), 201
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/pos/orders/<int:order_id>/void', methods=['POST'])
@roles_required('admin', 'accountant', 'sales')
@idempotent('sale-void')
def void_sale(order_id):
    """Cancel a sale that was entered wrongly, credit sales included.

    Everything the sale did is undone in one transaction: stock goes back at the cost it left at, the customer's
    balance drops by the credit given, the original journal is reversed line for line, and the till loses the
    cash it took. The sale stays on record with status VOIDED, who cancelled it and why.
    Staff can cancel only their own sale while their till is still open. Admin and accountant can cancel any.
    A sale that already has a refund cannot be cancelled; the refund history would no longer add up.
    """
    from services.models import GeneralLedgerEntry, TillSession
    from services.ledger_service import post_gl_transaction
    data = request.get_json(silent=True) or {}
    try:
        reason = str(data.get('reason') or '').strip()
        if len(reason) < 4 or len(reason) > 200 or any(ch in reason for ch in '<>'):
            raise ValueError('Enter a reason for cancelling this sale (4-200 characters).')
        order = db.session.get(OrderHeader, order_id)
        if not order:
            return jsonify(status='error', message='Sale not found.'), 404
        if order.status == 'VOIDED':
            raise ValueError('This sale is already cancelled.')
        if order.status != 'COMPLETED':
            raise ValueError('Only a completed sale can be cancelled.')
        owner = g.user.role in ('admin', 'accountant')
        location = resolve_location(order.location_id if owner else None)
        if location.id != order.location_id:
            raise ValueError('This sale belongs to another outlet.')
        if SalesRefund.query.filter_by(order_id=order.id).first():
            raise ValueError('This sale already has a refund. Cancel is not possible; record the remaining return as a refund.')

        till = (TillSession.query.filter_by(id=order.till_session_id).with_for_update().first()
                if order.till_session_id else None)
        till_open = bool(till and till.status == 'OPEN')
        if not owner:
            if not till_open or till.cashier_name != g.user.username:
                raise ValueError('You can only cancel your own sale while your till is still open. Ask an admin.')
            if order.created_at and datetime.utcnow() - order.created_at > timedelta(hours=24):
                raise ValueError('This sale is more than 24 hours old. Ask an admin to cancel it.')

        splits = PaymentSplit.query.filter_by(order_id=order.id).all()
        cash_tendered = sum(p.amount or 0.0 for p in splits if p.payment_method == 'CASH')
        net_cash = round(cash_tendered - min(order.change_due or 0.0, cash_tendered), 2)
        if till_open and net_cash > (till.expected_cash or 0.0) + 0.001:
            raise ValueError('The till holds less cash than this sale took in. Record the cash movement first or ask an admin.')

        original = GeneralLedgerEntry.query.filter_by(transaction_ref=order.sale_id, source_type='POS').all()
        if not original:
            raise ValueError('No accounting entry was found for this sale, so it cannot be reversed safely. Ask an admin.')

        ref = 'VOID-' + uuid.uuid4().hex[:8].upper()
        legs = [(e.account_code, e.credit or 0.0, e.debit or 0.0) for e in original]
        post_gl_transaction(ref, legs, 'SALE_VOID', order.id, skip_zero=True)

        restocked = 0.0
        for line in OrderLine.query.filter_by(order_id=order.id).all():
            ingredient = db.session.get(FeedIngredient, line.ingredient_id)
            if not ingredient or ingredient.category == 'Milling Service':
                continue
            kg = rcpt.line_kg(line)
            if kg <= 0:
                continue
            cost = line.unit_cost_per_kg or location_stock(location.id, ingredient.id).unit_cost_per_kg or 0.0
            receive_stock(location.id, ingredient, kg, cost, 'SALE_VOID', ref,
                          'Cancelled sale %s' % (order.sale_id or order.id))
            restocked += kg

        credit_reversed = 0.0
        if (order.credit_amount or 0.0) > 0 and order.customer_id:
            customer = Customer.query.filter_by(id=order.customer_id).with_for_update().first()
            if customer:
                credit_reversed = round(order.credit_amount, 2)
                customer.current_balance = round((customer.current_balance or 0.0) - credit_reversed, 2)

        if till_open and net_cash:
            till.expected_cash = round((till.expected_cash or 0.0) - net_cash, 2)

        order.status = 'VOIDED'
        order.voided_at = datetime.utcnow()
        order.voided_by = g.user.username
        order.void_reason = reason
        order.void_reference = ref
        db.session.commit()
        return jsonify(status='success', reference=ref, sale_id=order.sale_id,
                       restocked_kg=round(restocked, 3), credit_reversed=credit_reversed,
                       cash_taken_from_till=net_cash if till_open else 0.0,
                       till_closed_note=None if (till_open or not net_cash) else
                       'That till was already closed. The cash reversal is in the books but not in the closed till count.'), 200
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)


@pos_bp.route('/api/inventory/adjust', methods=['POST'])
@roles_required('admin', 'warehouse')
@idempotent('stock-adjust')
def adjust_inventory():
    data = request.get_json(silent=True) or {}
    try:
        location = resolve_location(data.get('location_id'))
        ingredient = db.session.get(FeedIngredient, int(data.get('ingredient_id')))
        delta = float(data.get('delta_kg'))
        reason = str(data.get('reason') or '').strip()
        if not ingredient or not math.isfinite(delta) or abs(delta) < 0.000001:
            raise ValueError('Choose an item and enter a non-zero valid adjustment.')
        if len(reason) < 4 or len(reason) > 200:
            raise ValueError('Enter an adjustment reason (4–200 characters).')
        balance = location_stock(location.id, ingredient.id, lock=True)
        adjustment_value = round(abs(delta) * (balance.unit_cost_per_kg or 0.0), 2)
        ref = 'ADJ-' + uuid.uuid4().hex[:10].upper()
        change_stock(location.id, ingredient, delta, 'STOCK_ADJUSTMENT', ref, reason)
        from services.ledger_service import post_gl_transaction
        if delta < 0:
            legs = [('5100', adjustment_value, 0.0), ('1200', 0.0, adjustment_value)]
        else:
            legs = [('1200', adjustment_value, 0.0), ('5400', 0.0, adjustment_value)]
        # A zero-cost item has nothing to value; stock still moves, the ledger gets no empty journal.
        if adjustment_value >= 0.005:
            post_gl_transaction(ref, legs, 'STOCK_ADJUSTMENT', ingredient.id)
        db.session.commit()
        return jsonify(status='success', quantity_kg=location_stock(location.id, ingredient.id).quantity_kg)
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/inventory/transfers', methods=['POST'])
@roles_required('admin', 'warehouse')
@idempotent('transfer-send')
def transfer_inventory():
    """Dispatch one or many items to another outlet in ONE action. Pass `items: [{ingredient_id, quantity_kg}]`
    (the older single ingredient_id / quantity_kg body still works). Either every line is dispatched or none is."""
    data = request.get_json(silent=True) or {}
    try:
        source = resolve_location(data.get('from_location_id'))
        destination = db.session.get(Location, int(data.get('to_location_id')))
        reason = str(data.get('reason') or '').strip()
        if not source or not destination or source.id == destination.id:
            raise ValueError('Choose two different valid outlets.')
        if len(reason) < 4 or len(reason) > 200:
            raise ValueError('Enter a transfer reason (4\u2013200 characters).')
        raw_items = data.get('items')
        if raw_items is None:
            raw_items = [{'ingredient_id': data.get('ingredient_id'), 'quantity_kg': data.get('quantity_kg')}]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError('Add at least one item to transfer.')
        if len(raw_items) > 40:
            raise ValueError('A transfer can carry at most 40 items. Split it into two.')
        wanted = {}                                   # the same item twice becomes one line
        for entry in raw_items:
            try:
                iid, qty = int((entry or {}).get('ingredient_id')), float((entry or {}).get('quantity_kg'))
            except (TypeError, ValueError):
                raise ValueError('Every line needs an item and a quantity in kg.')
            if not math.isfinite(qty) or qty <= 0 or qty > 10_000_000:
                raise ValueError('Every quantity must be above zero.')
            wanted[iid] = wanted.get(iid, 0.0) + qty
        items = []
        for iid, qty in wanted.items():
            ingredient = db.session.get(FeedIngredient, iid)
            if not ingredient:
                raise ValueError('One of the items no longer exists. Reload and try again.')
            items.append((ingredient, qty))
        base = 'TRF-' + uuid.uuid4().hex[:10].upper()
        refs = []
        for n, (ingredient, qty) in enumerate(items, start=1):
            ref = base if len(items) == 1 else f'{base}-{n}'
            source_stock = location_stock(source.id, ingredient.id, lock=True)
            dispatch_cost = source_stock.unit_cost_per_kg or 0.0
            change_stock(source.id, ingredient, -qty, 'TRANSFER_OUT', ref, reason)      # raises if short: nothing is kept
            db.session.add(InventoryTransfer(transfer_no=ref, from_location_id=source.id,
                                             to_location_id=destination.id, ingredient_id=ingredient.id,
                                             quantity_kg=qty, received_quantity_kg=0.0,
                                             unit_cost_per_kg=dispatch_cost,
                                             status='IN_TRANSIT', reason=reason,
                                             created_by=g.user.username))
            refs.append(ref)
        db.session.commit()
        return jsonify(status='success', transfer_no=refs[0], transfer_nos=refs, lines=len(refs), status_text='IN_TRANSIT')
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/inventory/transfers/incoming', methods=['GET'])
@roles_required('admin', 'sales', 'warehouse')
def incoming_inventory_transfers():
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    query = InventoryTransfer.query.filter(
        InventoryTransfer.to_location_id == location.id,
        InventoryTransfer.status.in_(('IN_TRANSIT', 'PARTIALLY_RECEIVED')))
    rows = []
    for transfer in query.order_by(InventoryTransfer.created_at.asc()).all():
        ingredient = db.session.get(FeedIngredient, transfer.ingredient_id)
        source = db.session.get(Location, transfer.from_location_id)
        remaining = round((transfer.quantity_kg or 0.0) - (transfer.received_quantity_kg or 0.0), 6)
        rows.append({'id': transfer.id, 'transfer_no': transfer.transfer_no,
                     'item': ingredient.name if ingredient else 'Deleted item',
                     'from_location': source.name if source else 'Unknown location',
                     'quantity_kg': transfer.quantity_kg,
                     'received_quantity_kg': transfer.received_quantity_kg or 0.0,
                     'remaining_quantity_kg': remaining, 'reason': transfer.reason,
                     'created_by': transfer.created_by or '',
                     'created_at': transfer.created_at.strftime('%Y-%m-%d %H:%M') if transfer.created_at else ''})
    return jsonify(location_id=location.id, location_name=location.name, transfers=rows)

@pos_bp.route('/api/inventory/transfers/<int:transfer_id>/receive', methods=['POST'])
@roles_required('admin', 'sales', 'warehouse')
@idempotent('transfer-recv')
def receive_inventory_transfer(transfer_id):
    data = request.get_json(silent=True) or {}
    try:
        transfer = InventoryTransfer.query.filter_by(id=transfer_id).with_for_update().first()
        if not transfer:
            return jsonify(status='error', message='Transfer not found.'), 404
        location = resolve_location(transfer.to_location_id if g.user.role == 'admin' else None)
        if location.id != transfer.to_location_id:
            raise ValueError('This transfer is addressed to a different outlet.')
        if transfer.status not in ('IN_TRANSIT', 'PARTIALLY_RECEIVED'):
            raise ValueError('This transfer has already been received or closed.')
        quantity = float(data.get('quantity_kg'))
        note = str(data.get('note') or '').strip()
        remaining = round((transfer.quantity_kg or 0.0) - (transfer.received_quantity_kg or 0.0), 6)
        if not math.isfinite(quantity) or quantity <= 0 or quantity > remaining + 0.000001:
            raise ValueError(f'Enter a receipt quantity above 0 and no more than {remaining:.2f} kg.')
        if len(note) > 200 or any(ch in note for ch in '<>'):
            raise ValueError('Receipt note must be 200 characters or fewer.')
        ingredient = db.session.get(FeedIngredient, transfer.ingredient_id)
        if not ingredient:
            raise ValueError('The transferred inventory item no longer exists.')
        receipt_ref = f'{transfer.transfer_no}-REC-{uuid.uuid4().hex[:6].upper()}'
        receive_stock(location.id, ingredient, quantity, transfer.unit_cost_per_kg or 0.0,
                      'TRANSFER_IN', receipt_ref,
                      note or f'Received against {transfer.transfer_no}')
        db.session.add(InventoryTransferReceipt(transfer_id=transfer.id, quantity_kg=quantity,
                                                received_by=g.user.username, note=note or None))
        transfer.received_quantity_kg = round((transfer.received_quantity_kg or 0.0) + quantity, 6)
        transfer.received_by = g.user.username
        if transfer.received_quantity_kg >= transfer.quantity_kg - 0.000001:
            transfer.received_quantity_kg = transfer.quantity_kg
            transfer.status = 'RECEIVED'
            from datetime import datetime
            transfer.completed_at = datetime.utcnow()
        else:
            transfer.status = 'PARTIALLY_RECEIVED'
        db.session.commit()
        return jsonify(status='success', transfer_no=transfer.transfer_no,
                       received_quantity_kg=transfer.received_quantity_kg,
                       remaining_quantity_kg=max(0.0, round(transfer.quantity_kg - transfer.received_quantity_kg, 6)),
                       transfer_status=transfer.status)
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/inventory/transfers/<int:transfer_id>/close-short', methods=['POST'])
@roles_required('admin', 'sales', 'warehouse')
@idempotent('transfer-short')
def close_transfer_shortfall(transfer_id):
    data = request.get_json(silent=True) or {}
    try:
        transfer = InventoryTransfer.query.filter_by(id=transfer_id).with_for_update().first()
        if not transfer:
            return jsonify(status='error', message='Transfer not found.'), 404
        location = resolve_location(transfer.to_location_id if g.user.role == 'admin' else None)
        if location.id != transfer.to_location_id:
            raise ValueError('Only the receiving outlet can close this transfer short.')
        if transfer.status not in ('IN_TRANSIT', 'PARTIALLY_RECEIVED'):
            raise ValueError('This transfer is already closed.')
        reason = str(data.get('reason') or '').strip()
        if len(reason) < 4 or len(reason) > 200 or any(ch in reason for ch in '<>'):
            raise ValueError('Enter a shortfall reason (4–200 characters).')
        shortfall = round((transfer.quantity_kg or 0.0) - (transfer.received_quantity_kg or 0.0), 6)
        if shortfall <= 0:
            raise ValueError('There is no remaining quantity to close short.')
        loss_value = round(shortfall * (transfer.unit_cost_per_kg or 0.0), 2)
        ref = f'{transfer.transfer_no}-SHORT'
        if loss_value > 0:
            from services.ledger_service import post_gl_transaction
            post_gl_transaction(ref, [('5100', loss_value, 0.0), ('1200', 0.0, loss_value)], 'TRANSFER_SHORTFALL', transfer.id)
        from datetime import datetime
        transfer.shortfall_quantity_kg = shortfall
        transfer.shortfall_reason = reason
        transfer.closed_by = g.user.username
        transfer.status = 'RECEIVED_SHORT'
        transfer.completed_at = datetime.utcnow()
        db.session.commit()
        return jsonify(status='success', transfer_no=transfer.transfer_no,
                       shortfall_quantity_kg=shortfall, loss_value=loss_value,
                       transfer_status=transfer.status)
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

EXPENSE_CATEGORIES = {
    'TRANSPORT': ('Transport', '5300'), 'UTILITIES': ('KPLC / Utilities', '5310'),
    'MEALS': ('Staff lunch / meals', '5320'), 'RENT': ('Rent', '5330'),
    'REPAIRS': ('Repairs and maintenance', '5340'),
    'SUPPLIES': ('Operating supplies', '5350'), 'OTHER': ('Other', '5390'),
}

@pos_bp.route('/api/expenses', methods=['GET', 'POST'])
@roles_required(*ALL_STAFF)
@idempotent('expense')
def operating_expenses():
    if request.method == 'GET':
        try:
            location = resolve_location(request.args.get('location_id'))
        except ValueError as exc:
            return error_response(exc)
        records = OperatingExpense.query.filter_by(location_id=location.id).order_by(
            OperatingExpense.created_at.desc()).limit(100).all()
        return jsonify(location_id=location.id, location_name=location.name,
                       expenses=[{'reference': e.reference, 'category': EXPENSE_CATEGORIES.get(e.category, (e.category, ''))[0],
                                  'amount': e.amount, 'payment_method': e.payment_method,
                                  'description': e.description, 'created_by': e.created_by,
                                  'created_at': e.created_at.strftime('%Y-%m-%d %H:%M') if e.created_at else ''}
                                 for e in records])
    data = request.get_json(silent=True) or {}
    try:
        business_hours.require_open_for(g.user)
        location = resolve_location(data.get('location_id'))
        category = str(data.get('category') or '').strip().upper()
        method = str(data.get('payment_method') or '').strip().upper()
        description = str(data.get('description') or '').strip()
        amount = round(float(data.get('amount')), 2)
        if category not in EXPENSE_CATEGORIES:
            raise ValueError('Choose a valid expense category.')
        if method not in ('CASH', 'MPESA', 'BANK'):
            raise ValueError('Choose Cash, M-Pesa, or Bank as the payment method.')
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError('Expense amount must be above zero.')
        if not description or len(description) > 200 or any(ch in description for ch in '<>'):
            raise ValueError('Enter a description of 1–200 characters.')
        till = None
        if method == 'CASH':
            till = active_till(location.id, g.user.username, lock=True)
            if not till:
                raise ValueError('Open your outlet till before recording a cash expense.')
            if amount > (till.expected_cash or 0.0) + 0.001:
                raise ValueError('Cash expense exceeds the expected cash available in this till.')
        ref = 'EXP-' + uuid.uuid4().hex[:10].upper()
        expense = OperatingExpense(reference=ref, location_id=location.id,
                                   till_session_id=till.id if till else None,
                                   category=category, amount=amount, payment_method=method,
                                   description=description, created_by=g.user.username)
        db.session.add(expense)
        if till:
            till.expected_cash = round((till.expected_cash or 0.0) - amount, 2)
        from services.ledger_service import post_gl_transaction
        expense_account = EXPENSE_CATEGORIES[category][1]
        payment_account = {'CASH': '1000', 'MPESA': '1010', 'BANK': '1020'}[method]
        post_gl_transaction(ref, [(expense_account, amount, 0.0), (payment_account, 0.0, amount)], 'OPERATING_EXPENSE', None)
        db.session.commit()
        return jsonify(status='success', reference=ref), 201
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)

@pos_bp.route('/api/sales-history', methods=['GET'])
@roles_required(*SALES_FLOOR_STAFF)
def get_sales_history():
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    query = OrderHeader.query.filter_by(location_id=location.id)
    period = (request.args.get('period') or '').strip()
    if period:
        window = _period_windows().get(period)
        if not window:
            return jsonify(status='error', message='Unknown period.'), 400
        start, end = _utc_window(*window)
        query = query.filter(OrderHeader.created_at >= start, OrderHeader.created_at < end,
                             OrderHeader.status == 'COMPLETED')
    if request.args.get('credit_only') in ('1', 'true', 'True'):
        query = query.filter(OrderHeader.credit_amount > 0)
    if request.args.get('sort') == 'credit':
        query = query.order_by(OrderHeader.credit_amount.desc(), OrderHeader.created_at.desc())
    else:
        query = query.order_by(OrderHeader.created_at.desc())
    try:
        offset = max(0, int(request.args.get('offset', 0)))
    except ValueError:
        offset = 0
    page_size = 30 if not (period or request.args.get('credit_only')) else 50
    try:
        asked = int(request.args.get('limit', 0))
    except ValueError:
        asked = 0
    if asked > 0:
        page_size = min(asked, 200)
    orders = query.offset(offset).limit(page_size + 1).all()
    has_more = len(orders) > page_size
    orders = orders[:page_size]
    out = []
    for o in orders:
        cust = db.session.get(Customer, o.customer_id) if o.customer_id else None
        lines = OrderLine.query.filter_by(order_id=o.id).all()
        splits = PaymentSplit.query.filter_by(order_id=o.id).all()
        refunds = SalesRefund.query.filter_by(order_id=o.id).order_by(SalesRefund.created_at).all()
        refunded = sum(r.amount or 0.0 for r in refunds)
        net_paid = max(0.0, (o.paid_amount or 0.0) - (o.change_due or 0.0))
        out.append({
            'order_id': o.id,
            'sale_id': o.sale_id, 'created_at': o.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'status': o.status, 'void_reason': o.void_reason or '', 'voided_by': o.voided_by or '',
            'customer_name': cust.name if cust else 'Walk-In Cash Customer',
            'total_amount': o.total_amount, 'paid_amount': o.paid_amount, 'credit_amount': o.credit_amount,
            'payments': [{'method': p.payment_method, 'amount': p.amount} for p in splits],
            'refunded_amount': round(refunded, 2),
            'refundable_amount': round(max(0.0, net_paid - refunded), 2),
            'refunds': [{'reference': r.reference, 'amount': r.amount,
                         'payment_method': r.payment_method, 'reason': r.reason,
                         'created_by': r.created_by,
                         'created_at': r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else ''}
                        for r in refunds],
            'items': [{'order_line_id': l.id, 'ingredient_id': l.ingredient_id,
                       'name': (getattr(db.session.get(FeedIngredient, l.ingredient_id), 'name', None) or '(deleted item)'),
                       'qty_entered': l.qty_entered, 'unit': l.unit_type,
                       'quantity_kg': (l.qty_entered or 0.0) * (float(str(l.unit_type).upper().split('KG BAG')[0]) if l.unit_type and 'KG BAG' in str(l.unit_type).upper() else 1.0),
                       'returned_kg': round(db.session.query(db.func.sum(SalesRefundLine.quantity_kg)).join(
                           SalesRefund, SalesRefund.id == SalesRefundLine.refund_id).filter(
                               SalesRefund.order_id == o.id, SalesRefundLine.order_line_id == l.id).scalar() or 0.0, 3),
                       'subtotal': l.subtotal} for l in lines]
        })
    resp = jsonify(out)
    resp.headers['X-Has-More'] = '1' if has_more else '0'
    return resp


@pos_bp.route('/api/customers/<int:customer_id>', methods=['PUT', 'PATCH'])
@roles_required(*ALL_STAFF)
def edit_customer(customer_id):
    cust = db.session.get(Customer, customer_id)
    if not cust:
        return jsonify(status='error', message='Customer not found.'), 404
    is_owner = g.user.role in ('admin', 'accountant')
    if not is_owner and cust.location_id != getattr(g.user, 'location_id', None):
        return jsonify(status='error', message='This customer belongs to another outlet.'), 403
    data = request.get_json(silent=True) or {}
    name = str(data.get('name', cust.name) or '').strip()
    phone = str(data.get('phone', cust.phone) or '').strip()[:20]
    loc = str(data.get('location', cust.location) or '').strip()[:100]
    ctype = str(data.get('customer_type', cust.customer_type) or 'RETAIL').strip()[:20]
    if not name or len(name) > 100 or any(ch in (name + phone + loc + ctype) for ch in '<>'):
        return jsonify(status='error', message='Invalid customer details.'), 400
    cust.name, cust.phone, cust.location, cust.customer_type = name, phone, loc, ctype
    if is_owner and data.get('outlet_id') not in (None, ''):
        outlet = db.session.get(Location, int(data['outlet_id']))
        if not outlet:
            return jsonify(status='error', message='Unknown outlet.'), 400
        cust.location_id = outlet.id
    db.session.commit()
    return jsonify(status='success', customer_id=cust.id)


LOCAL_OFFSET = timedelta(hours=3)  # Africa/Nairobi; same as reports.LOCAL_UTC_OFFSET


def _utc_window(first_day, last_day):
    start = datetime.combine(first_day, time.min) - LOCAL_OFFSET
    end = datetime.combine(last_day + timedelta(days=1), time.min) - LOCAL_OFFSET
    return start, end


def _period_windows():
    today = (datetime.utcnow() + LOCAL_OFFSET).date()
    return {
        'today': (today, today),
        'yesterday': (today - timedelta(days=1), today - timedelta(days=1)),
        'this_week': (today - timedelta(days=today.weekday()), today),   # Monday to today
        'this_month': (today.replace(day=1), today),
        'this_year': (today.replace(month=1, day=1), today),
    }


@pos_bp.route('/api/sales-history/summary', methods=['GET'])
@roles_required(*SALES_FLOOR_STAFF)
def sales_summary():
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    windows = _period_windows()
    out = {}
    for label, (first, last) in windows.items():
        start, end = _utc_window(first, last)
        count, gross, credit = db.session.query(
            db.func.count(OrderHeader.id), db.func.coalesce(db.func.sum(OrderHeader.total_amount), 0.0),
            db.func.coalesce(db.func.sum(OrderHeader.credit_amount), 0.0)).filter(
            OrderHeader.location_id == location.id, OrderHeader.created_at >= start,
            OrderHeader.created_at < end, OrderHeader.status == 'COMPLETED').one()
        refunds = db.session.query(db.func.coalesce(db.func.sum(SalesRefund.amount), 0.0)).filter(
            SalesRefund.location_id == location.id, SalesRefund.created_at >= start,
            SalesRefund.created_at < end).scalar() or 0.0
        out[label] = {'from': first.isoformat(), 'to': last.isoformat(), 'orders': count,
                      'gross_sales': round(gross, 2), 'refunds': round(refunds, 2),
                      'net_sales': round(gross - refunds, 2), 'credit_given': round(credit, 2)}
    return jsonify(location=location.name, periods=out)


def _pack_kg_from_unit_type(unit_type):
    """'KG' -> 1, '45KG BAG' -> 45, 'KG SERVICE' -> 1 (service). Returns (kg_per_unit, is_bag, is_service)."""
    import re
    ut = str(unit_type or '').upper()
    if 'SERVICE' in ut:
        return 1.0, False, True
    m = re.match(r'\s*([0-9]+(?:\.[0-9]+)?)\s*KG\s*BAG', ut)
    if m:
        return float(m.group(1)), True, False
    return 1.0, False, False


@pos_bp.route('/api/sales-history/top-products', methods=['GET'])
@roles_required(*SALES_FLOOR_STAFF)
def top_products():
    """Best sellers for a period, by sales value: kg sold, bags sold, share of sales. Refunds are taken off.
    Profit is only returned to admin and accountant."""
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    windows = _period_windows()
    period = request.args.get('period') or 'this_month'
    if period not in windows:
        return jsonify(status='error', message='Unknown period.'), 400
    try:
        limit = max(1, min(50, int(request.args.get('limit') or 10)))
    except ValueError:
        limit = 10
    first, last = windows[period]
    start, end = _utc_window(first, last)
    rows = (db.session.query(OrderLine, OrderHeader.id)
            .join(OrderHeader, OrderHeader.id == OrderLine.order_id)
            .filter(OrderHeader.location_id == location.id, OrderHeader.status == 'COMPLETED',
                    OrderHeader.created_at >= start, OrderHeader.created_at < end).all())
    line_ids = [l.id for l, _ in rows]
    refunded_kg = {}
    if line_ids:
        for lid, kg in db.session.query(SalesRefundLine.order_line_id, db.func.sum(SalesRefundLine.quantity_kg)) \
                .filter(SalesRefundLine.order_line_id.in_(line_ids)).group_by(SalesRefundLine.order_line_id).all():
            refunded_kg[lid] = kg or 0.0
    agg = {}
    for line, _oid in rows:
        pack, is_bag, is_service = _pack_kg_from_unit_type(line.unit_type)
        gross_kg = (line.qty_entered or 0.0) * pack
        kg = max(0.0, gross_kg - refunded_kg.get(line.id, 0.0))
        share = (kg / gross_kg) if gross_kg > 0 else 0.0
        revenue = (line.subtotal or 0.0) * share
        a = agg.setdefault(line.ingredient_id, {'kg': 0.0, 'bags': 0.0, 'revenue': 0.0, 'cost': 0.0, 'sales': set()})
        a['kg'] += kg
        a['bags'] += (line.qty_entered or 0.0) * share if is_bag else 0.0
        a['revenue'] += revenue
        a['cost'] += kg * (line.unit_cost_per_kg or 0.0) if not is_service else 0.0
        a['sales'].add(_oid)
    names = {i.id: i.name for i in FeedIngredient.query.filter(FeedIngredient.id.in_(list(agg) or [0])).all()}
    total = sum(a['revenue'] for a in agg.values())
    show_profit = getattr(g.user, 'role', None) in ('admin', 'accountant')
    ranked = sorted(agg.items(), key=lambda kv: kv[1]['revenue'], reverse=True)[:limit]
    products = []
    for iid, a in ranked:
        row = {'id': iid, 'name': names.get(iid, 'Item'), 'kg_sold': round(a['kg'], 2), 'bags_sold': round(a['bags'], 2),
               'sales': round(a['revenue'], 2), 'orders': len(a['sales']),
               'share_pct': round(100.0 * a['revenue'] / total, 1) if total > 0 else 0.0}
        if show_profit:
            row['profit'] = round(a['revenue'] - a['cost'], 2)
        products.append(row)
    return jsonify(location=location.name, period=period, **{'from': first.isoformat(), 'to': last.isoformat()},
                   total_sales=round(total, 2), products=products, show_profit=show_profit)
