from services.idempotency import idempotent
import math
import uuid
from flask import Blueprint, jsonify, request, g
from services.errors import error_response
from sqlalchemy import func
from routes.auth import roles_required
from services.models import db, Supplier, SupplierTxn
payables_bp = Blueprint('payables', __name__)
# Chart of accounts used for purchases and supplier payments.
ACC_INVENTORY = '1200'
ACC_CASH = '1000'
ACC_PAYABLE = '2000'
def _payment_account(method):
    return {'CASH': '1000', 'MPESA': '1010', 'BANK': '1020'}.get(method, ACC_CASH)
def _balances():
    bought = dict(db.session.query(SupplierTxn.supplier_id, func.sum(SupplierTxn.amount))
                  .filter(SupplierTxn.kind == 'PURCHASE').group_by(SupplierTxn.supplier_id).all())
    paid = dict(db.session.query(SupplierTxn.supplier_id, func.sum(SupplierTxn.amount))
                .filter(SupplierTxn.kind == 'PAYMENT').group_by(SupplierTxn.supplier_id).all())
    out = {}
    for sid in set(bought) | set(paid):
        out[sid] = round((bought.get(sid) or 0) - (paid.get(sid) or 0), 2)
    return out
def record_purchase(supplier_id, po_id, ref, amount, method, username):
    """Books a receipt: inventory in, and either cash out or a supplier payable."""
    from services.ledger_service import post_gl_transaction
    amount = round(amount, 2)
    if amount <= 0:
        return
    credit_account = ACC_PAYABLE if method == 'ON_ACCOUNT' else _payment_account(method)
    post_gl_transaction(ref, [(ACC_INVENTORY, amount, 0.0), (credit_account, 0.0, amount)], 'PURCHASE', po_id)
    if method == 'ON_ACCOUNT':
        db.session.add(SupplierTxn(supplier_id=supplier_id, po_id=po_id, ref=ref,
                                   kind='PURCHASE', amount=amount, method='ON_ACCOUNT',
                                   created_by=username))
def _supplier_products(supplier_ids):
    """What each supplier has actually sold us: from purchase orders, with last unit cost and last date.
    Costs on a PO line are per purchase unit (bag, kg, ton), so the unit is shown with the cost."""
    from services.models import PurchaseOrderHeader, PurchaseOrderLine, FeedIngredient
    if not supplier_ids:
        return {}
    rows = (db.session.query(PurchaseOrderHeader.supplier_id, PurchaseOrderLine.ingredient_id,
                             PurchaseOrderLine.unit_cost, PurchaseOrderLine.purchase_uom, PurchaseOrderHeader.order_date)
            .join(PurchaseOrderLine, PurchaseOrderLine.po_header_id == PurchaseOrderHeader.id)
            .filter(PurchaseOrderHeader.supplier_id.in_(list(supplier_ids)),
                    PurchaseOrderHeader.status != 'CANCELLED')
            .order_by(PurchaseOrderHeader.order_date).all())
    names = {i.id: i.name for i in FeedIngredient.query.all()}
    out = {}
    for sid, ing_id, cost, uom, when in rows:
        per = out.setdefault(sid, {})
        per[ing_id] = dict(item=names.get(ing_id, 'Unknown item'), last_unit_cost=round(cost or 0.0, 2),
                           unit=(uom or 'KG').upper(), last_bought=when.strftime('%Y-%m-%d') if when else '',
                           orders=per.get(ing_id, {}).get('orders', 0) + 1)
    return {sid: sorted(v.values(), key=lambda r: r['item'].lower()) for sid, v in out.items()}


def _supplier_totals():
    bought = dict(db.session.query(SupplierTxn.supplier_id, func.sum(SupplierTxn.amount))
                  .filter(SupplierTxn.kind == 'PURCHASE').group_by(SupplierTxn.supplier_id).all())
    paid = dict(db.session.query(SupplierTxn.supplier_id, func.sum(SupplierTxn.amount))
                .filter(SupplierTxn.kind == 'PAYMENT').group_by(SupplierTxn.supplier_id).all())
    last_pay = dict(db.session.query(SupplierTxn.supplier_id, func.max(SupplierTxn.created_at))
                    .filter(SupplierTxn.kind == 'PAYMENT').group_by(SupplierTxn.supplier_id).all())
    last_buy = dict(db.session.query(SupplierTxn.supplier_id, func.max(SupplierTxn.created_at))
                    .filter(SupplierTxn.kind == 'PURCHASE').group_by(SupplierTxn.supplier_id).all())
    return bought, paid, last_pay, last_buy


@payables_bp.route('/api/admin/payables')
@roles_required('admin', 'accountant')
def payables_list():
    """Every supplier with phone, location, the products they supply and what we owe them.
    Suppliers we owe nothing are included (owed 0), so the list works as the supplier directory too.
    ?owing=1 shows only suppliers with a balance."""
    bought, paid, last_pay, last_buy = _supplier_totals()
    suppliers = Supplier.query.order_by(Supplier.name).all()
    products = _supplier_products({s.id for s in suppliers})
    rows = []
    for sup in suppliers:
        total_bought, total_paid = round(bought.get(sup.id) or 0.0, 2), round(paid.get(sup.id) or 0.0, 2)
        owed = round(total_bought - total_paid, 2)
        listed = products.get(sup.id, [])
        rows.append({
            'supplier_id': sup.id, 'name': sup.name, 'phone': sup.phone or '', 'location': sup.location or '',
            'items_dealing': sup.items_dealing or '',
            'products': [p['item'] for p in listed], 'product_details': listed,
            'total_bought_on_account': total_bought, 'total_paid': total_paid, 'owed': owed,
            'last_purchase': last_buy[sup.id].strftime('%Y-%m-%d') if last_buy.get(sup.id) else '',
            'last_payment': last_pay[sup.id].strftime('%Y-%m-%d') if last_pay.get(sup.id) else ''})
    if request.args.get('owing') in ('1', 'true', 'True'):
        rows = [r for r in rows if r['owed'] > 0.005]
    rows.sort(key=lambda r: (-r['owed'], r['name'].lower()))
    total = round(sum(r['owed'] for r in rows if r['owed'] > 0), 2)
    return jsonify({'total_owed': total, 'count': len(rows), 'suppliers': rows})


def _parse_day(text):
    from datetime import datetime as _dt
    if not text:
        return None
    try:
        return _dt.strptime(str(text)[:10], '%Y-%m-%d').date()
    except ValueError:
        raise ValueError('Dates must look like 2026-12-31.')


def _supplier_statement(sup, d_from=None, d_to=None):
    """Bank-statement view of what we owe one supplier: purchases on account raise it, payments lower it,
    each line carries the running balance. Same layout as the customer statement."""
    from datetime import timedelta
    offset = timedelta(hours=3)
    txns = (SupplierTxn.query.filter_by(supplier_id=sup.id)
            .order_by(SupplierTxn.created_at, SupplierTxn.id).all())
    po_numbers = {}
    po_ids = {t.po_id for t in txns if t.po_id}
    if po_ids:
        from services.models import PurchaseOrderHeader
        po_numbers = {p.id: p.po_number for p in PurchaseOrderHeader.query.filter(PurchaseOrderHeader.id.in_(po_ids)).all()}
    running, rows = 0.0, []
    for t in txns:
        charge = t.amount if t.kind == 'PURCHASE' else 0.0
        paid = t.amount if t.kind == 'PAYMENT' else 0.0
        running = round(running + charge - paid, 2)
        local = (t.created_at + offset) if t.created_at else None
        if t.kind == 'PURCHASE':
            desc = 'Goods on account' + (' (PO %s)' % po_numbers[t.po_id] if t.po_id in po_numbers else '')
        else:
            desc = 'Payment (%s)' % (t.method or '').title().replace('Mpesa', 'M-Pesa')
        if t.note:
            desc += ': ' + t.note
        rows.append(dict(day=local.date() if local else None, date=local.strftime('%Y-%m-%d %H:%M') if local else '',
                         kind=t.kind, ref=t.ref or '', description=desc, debit=round(charge, 2), credit=round(paid, 2),
                         balance=running, by=t.created_by or ''))
    opening = 0.0
    if d_from:
        for r in rows:
            if r['day'] and r['day'] < d_from:
                opening = r['balance']
    shown = [r for r in rows if (not d_from or (r['day'] and r['day'] >= d_from))
             and (not d_to or (r['day'] and r['day'] <= d_to))]
    closing = shown[-1]['balance'] if shown else opening
    return dict(opening_balance=round(opening, 2), closing_balance=round(closing, 2),
                total_purchases=round(sum(r['debit'] for r in shown), 2),
                total_payments=round(sum(r['credit'] for r in shown), 2),
                balance_now=round(running, 2), entries=[{k: v for k, v in r.items() if k != 'day'} for r in shown])


def _supplier_header(sup):
    products = _supplier_products({sup.id}).get(sup.id, [])
    return dict(supplier_id=sup.id, name=sup.name, phone=sup.phone or '', location=sup.location or '',
                items_dealing=sup.items_dealing or '', products=[p['item'] for p in products], product_details=products)


@payables_bp.route('/api/admin/payables/<int:supplier_id>')
@roles_required('admin', 'accountant')
def payables_history(supplier_id):
    txns = (SupplierTxn.query.filter_by(supplier_id=supplier_id)
            .order_by(SupplierTxn.id.desc()).limit(50).all())
    return jsonify([{'ref': t.ref, 'kind': t.kind, 'amount': t.amount, 'method': t.method,
                     'note': t.note or '', 'by': t.created_by or '',
                     'date': t.created_at.strftime('%Y-%m-%d %H:%M') if t.created_at else ''}
                    for t in txns])


@payables_bp.route('/api/admin/payables/<int:supplier_id>/statement')
@roles_required('admin', 'accountant')
def supplier_statement(supplier_id):
    sup = db.session.get(Supplier, supplier_id)
    if not sup:
        return jsonify(status='error', message='Supplier not found.'), 404
    try:
        d_from, d_to = _parse_day(request.args.get('from')), _parse_day(request.args.get('to'))
    except ValueError as exc:
        return error_response(exc)
    out = _supplier_header(sup)
    out.update(status='success', period_from=d_from.isoformat() if d_from else '',
               period_to=d_to.isoformat() if d_to else '', **_supplier_statement(sup, d_from, d_to))
    return jsonify(out)


@payables_bp.route('/api/admin/payables/<int:supplier_id>/statement.pdf')
@roles_required('admin', 'accountant')
def supplier_statement_pdf(supplier_id):
    import io
    import re
    from datetime import datetime as _dt, timedelta
    from flask import Response
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    sup = db.session.get(Supplier, supplier_id)
    if not sup:
        return jsonify(status='error', message='Supplier not found.'), 404
    try:
        d_from, d_to = _parse_day(request.args.get('from')), _parse_day(request.args.get('to'))
    except ValueError as exc:
        return error_response(exc)
    head_data, st = _supplier_header(sup), _supplier_statement(sup, d_from, d_to)
    now = _dt.utcnow() + timedelta(hours=3)
    money = lambda v: '{:,.2f}'.format(v)
    esc = lambda x: str(x or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    styles = getSampleStyleSheet()
    norm = ParagraphStyle('n', parent=styles['Normal'], fontSize=10, leading=13)
    cell = ParagraphStyle('c', parent=styles['Normal'], fontSize=8.5, leading=10.5)
    sub = ParagraphStyle('s', parent=styles['Normal'], textColor=colors.HexColor('#555555'), fontSize=9)
    title = ParagraphStyle('t', parent=styles['Title'], fontSize=20, spaceAfter=0, alignment=0)
    period = ('%s to %s' % (d_from or 'start', d_to or now.date().isoformat())) if (d_from or d_to) else 'All activity'
    head = Table([[Paragraph('EMINING FEEDS', title), Paragraph('<b>SUPPLIER STATEMENT</b>', ParagraphStyle('r', parent=norm, alignment=2, fontSize=13))],
                  [Paragraph('Emining, Baringo, Kenya', sub), Paragraph('Statement date: %s' % now.strftime('%d %b %Y'), ParagraphStyle('r2', parent=sub, alignment=2))]],
                 colWidths=[(A4[0] - 36 * mm) * 0.55, (A4[0] - 36 * mm) * 0.45])
    head.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'BOTTOM'), ('LINEBELOW', (0, 1), (-1, 1), 1, colors.HexColor('#1f6f3f'))]))
    who = Paragraph('<b>%s</b><br/>%s<br/>%s<br/>Supplies: %s<br/>Period: %s' % (
        esc(sup.name), esc(sup.phone or 'No phone on file'), esc(sup.location or 'No location on file'),
        esc(', '.join(head_data['products']) or sup.items_dealing or 'not recorded'), esc(period)), norm)
    summary = Table([['Opening balance', money(st['opening_balance'])], ['Goods on account', money(st['total_purchases'])],
                     ['Payments made', money(st['total_payments'])], ['Closing balance', money(st['closing_balance'])]],
                    colWidths=[52 * mm, 30 * mm])
    summary.setStyle(TableStyle([('FONTSIZE', (0, 0), (-1, -1), 9), ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
                                 ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'), ('LINEABOVE', (0, -1), (-1, -1), 0.8, colors.black)]))
    top = Table([[who, summary]], colWidths=[(A4[0] - 36 * mm) - 84 * mm, 84 * mm])
    top.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    rows = [['Date', 'Ref', 'Description', 'Owed (KSh)', 'Paid (KSh)', 'Balance (KSh)'],
            ['', '', Paragraph('<b>Opening balance</b>', cell), '', '', money(st['opening_balance'])]]
    for e in st['entries']:
        rows.append([e['date'][:10], Paragraph(esc(e['ref']), cell), Paragraph(esc(e['description']), cell),
                     money(e['debit']) if e['debit'] else '', money(e['credit']) if e['credit'] else '', money(e['balance'])])
    rows.append(['', '', Paragraph('<b>Closing balance</b>', cell), money(st['total_purchases']), money(st['total_payments']), money(st['closing_balance'])])
    usable = A4[0] - 36 * mm
    table = Table(rows, colWidths=[20 * mm, 26 * mm, usable - (20 + 26 + 27 + 27 + 29) * mm, 27 * mm, 27 * mm, 29 * mm], repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1f6f3f')), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
                               ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 8.5),
                               ('ALIGN', (3, 0), (-1, -1), 'RIGHT'), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('LINEBELOW', (0, 0), (-1, -1), 0.3, colors.HexColor('#d0d7d2')),
                               ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f2f6f3')), ('FONTNAME', (3, -1), (-1, -1), 'Helvetica-Bold')]))
    notes = [Paragraph('<b>Amount we owe %s now: KSh %s</b>' % (esc(sup.name), money(st['balance_now'])), norm)]
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=14 * mm, bottomMargin=14 * mm,
                      title='Supplier statement - %s' % sup.name).build([head, Spacer(1, 6 * mm), top, Spacer(1, 6 * mm), table, Spacer(1, 6 * mm)] + notes)
    safe = re.sub(r'[^A-Za-z0-9]+', '_', sup.name or 'supplier').strip('_') or 'supplier'
    return Response(buf.getvalue(), mimetype='application/pdf', headers={
        'Content-Disposition': 'inline; filename=Emining_Supplier_Statement_%s_%s.pdf' % (safe, now.strftime('%Y-%m-%d'))})


@payables_bp.route('/api/admin/payables/<int:supplier_id>/pay', methods=['POST'])
@roles_required('admin', 'accountant')
@idempotent('supplier-pay')
def pay_supplier(supplier_id):
    data = request.get_json(silent=True) or {}
    try:
        amount = round(float(data.get('amount')), 2)
    except (TypeError, ValueError):
        return jsonify(status='error', message='Enter a valid amount.'), 400
    method = str(data.get('method') or 'CASH').upper()
    note = str(data.get('note') or '').strip()[:200]
    if not math.isfinite(amount) or amount <= 0:
        return jsonify(status='error', message='Amount must be above 0.'), 400
    if method not in ('CASH', 'MPESA', 'BANK'):
        return jsonify(status='error', message='Invalid payment method.'), 400
    if any(ch in note for ch in '<>'):
        return jsonify(status='error', message='Invalid note.'), 400
    if not db.session.get(Supplier, supplier_id):
        return jsonify(status='error', message='Supplier not found.'), 404
    owed = _balances().get(supplier_id, 0.0)
    if amount > owed + 0.01:
        return jsonify(status='error',
                       message='Payment of KSh %.2f is more than the KSh %.2f owed.' % (amount, owed)), 400
    ref = 'SPAY-' + uuid.uuid4().hex[:6].upper()
    try:
        from services.ledger_service import post_gl_transaction
        post_gl_transaction(ref, [(ACC_PAYABLE, amount, 0.0), (_payment_account(method), 0.0, amount)],
                            'SUPPLIER_PAYMENT', supplier_id)
        db.session.add(SupplierTxn(supplier_id=supplier_id, ref=ref, kind='PAYMENT',
                                   amount=amount, method=method, note=note,
                                   created_by=g.user.username))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return error_response(e, prefix='Could not record the payment: ')
    return jsonify(status='success', ref=ref, owed=round(owed - amount, 2))
