"""Reporting layer: read-only calculations over the ERP's own records.

Nothing here posts to the ledger or moves stock. The one table it writes is daily_summaries, a cache that can be
dropped and rebuilt from the sales records at any time.

Reporting days are Nairobi days (UTC+3), like the rest of the ERP.
"""
import math
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta

from services.db import db
from services.models import (
    Customer, CustomerDebtEntry, CustomerPayment, DailySummary, FeedIngredient, GoodsReceiptLine, GoodsReceiptNote,
    InventoryTransfer, ItemPrice, Location, LocationStock, OrderHeader, OrderLine, ProductionRun, SalesRefund,
    SavedFormula, Supplier,
)

LOCAL_OFFSET = timedelta(hours=3)

try:
    TARGET_MARGIN_PCT = float(os.environ.get('PRICE_TARGET_MARGIN_PCT', '15'))
except ValueError:
    TARGET_MARGIN_PCT = 15.0
if not 0 <= TARGET_MARGIN_PCT < 100:
    TARGET_MARGIN_PCT = 15.0

AGING_BUCKETS = (('0-30', 0, 30), ('31-60', 31, 60), ('61-90', 61, 90), ('90+', 91, 10 ** 6))


def today_local():
    return (datetime.utcnow() + LOCAL_OFFSET).date()


def day_window_utc(first, last):
    """UTC [start, end) covering the Nairobi days first..last inclusive."""
    return (datetime.combine(first, time.min) - LOCAL_OFFSET,
            datetime.combine(last + timedelta(days=1), time.min) - LOCAL_OFFSET)


def _line_kg(line):
    if line.qty_kg:
        return float(line.qty_kg)
    unit = str(line.unit_type or '').upper()
    size = 1.0
    if 'KG BAG' in unit:
        try:
            size = float(unit.split('KG BAG')[0].strip())
        except ValueError:
            size = 1.0
    return float(line.qty_entered or 0.0) * size


# --------------------------------------------------------------------------------------------------
# 1. Debtor aging
# --------------------------------------------------------------------------------------------------

def _bucket(days):
    for label, low, high in AGING_BUCKETS:
        if low <= days <= high:
            return label
    return '90+'


def debtor_aging(location_id=None, as_of=None):
    """Who owes us, and for how long.

    Repayments are applied to the oldest charges first (the usual way customers think about it), so what is left
    is aged from the date each remaining charge was made. Cancelled sales are ignored. If a customer's stored
    balance is higher than the itemised charges minus repayments, the difference is shown as 'unitemised'
    instead of being guessed into an age bucket.
    """
    now = as_of or datetime.utcnow()
    query = Customer.query.filter(Customer.current_balance > 0.005)
    if location_id:
        query = query.filter(Customer.location_id == location_id)
    customers = query.all()
    ids = [c.id for c in customers] or [0]

    charges = defaultdict(list)
    for e in CustomerDebtEntry.query.filter(CustomerDebtEntry.customer_id.in_(ids)).all():
        charges[e.customer_id].append((e.created_at or now, float(e.amount or 0.0)))
    for o in OrderHeader.query.filter(OrderHeader.customer_id.in_(ids), OrderHeader.credit_amount > 0,
                                      OrderHeader.status == 'COMPLETED').all():
        charges[o.customer_id].append((o.created_at or now, float(o.credit_amount or 0.0)))
    paid, last_paid = defaultdict(float), {}
    for p in CustomerPayment.query.filter(CustomerPayment.customer_id.in_(ids)).all():
        paid[p.customer_id] += float(p.amount or 0.0)
        if p.created_at and (p.customer_id not in last_paid or p.created_at > last_paid[p.customer_id]):
            last_paid[p.customer_id] = p.created_at
    outlets = {l.id: l.name for l in Location.query.all()}

    rows = []
    totals = {label: 0.0 for label, _, _ in AGING_BUCKETS}
    totals['unitemised'] = 0.0
    for c in customers:
        balance = round(float(c.current_balance or 0.0), 2)
        remaining_paid = paid[c.id]
        open_items, itemised_open = [], 0.0
        for when, amount in sorted(charges[c.id], key=lambda x: x[0]):
            take = min(amount, remaining_paid)
            remaining_paid -= take
            left = round(amount - take, 2)
            if left > 0.004:
                open_items.append((when, left))
                itemised_open += left
        buckets = {label: 0.0 for label, _, _ in AGING_BUCKETS}
        oldest_days = None
        for when, left in open_items:
            days = max(0, ((now + LOCAL_OFFSET).date() - (when + LOCAL_OFFSET).date()).days)
            buckets[_bucket(days)] += left
            oldest_days = days if oldest_days is None else max(oldest_days, days)
        unitemised = round(max(0.0, balance - itemised_open), 2)
        row = dict(customer_id=c.id, name=c.name, phone=c.phone or '', outlet=outlets.get(c.location_id, ''),
                   balance=balance, credit_limit=round(float(c.credit_limit or 0.0), 2),
                   buckets={k: round(v, 2) for k, v in buckets.items()}, unitemised=unitemised,
                   oldest_days=oldest_days,
                   last_payment=(last_paid[c.id] + LOCAL_OFFSET).strftime('%Y-%m-%d') if c.id in last_paid else '')
        for k, v in buckets.items():
            totals[k] += v
        totals['unitemised'] += unitemised
        rows.append(row)
    rows.sort(key=lambda r: (-(r['oldest_days'] if r['oldest_days'] is not None else -1), -r['balance']))
    total = round(sum(r['balance'] for r in rows), 2)
    return dict(as_of=(now + LOCAL_OFFSET).strftime('%Y-%m-%d'), total_owed=total, customers=len(rows),
                totals={k: round(v, 2) for k, v in totals.items()},
                over_60_pct=round(100 * (totals['61-90'] + totals['90+']) / total, 1) if total else 0.0,
                rows=rows)


# --------------------------------------------------------------------------------------------------
# 2. Daily summary table
# --------------------------------------------------------------------------------------------------

def _summarise_days(first, last, location_id=None):
    """Compute {(day, location_id): dict} for Nairobi days first..last from the raw sales records."""
    start, end = day_window_utc(first, last)
    out = {}

    def slot(local_dt, loc_id):
        key = (local_dt.date(), loc_id)
        return out.setdefault(key, dict(orders=0, kg_sold=0.0, gross_sales=0.0, discounts=0.0, net_sales=0.0, cogs=0.0,
                                        gross_profit=0.0, credit_issued=0.0, refunds=0.0, voided_orders=0, voided_value=0.0))

    q = OrderHeader.query.filter(OrderHeader.created_at >= start, OrderHeader.created_at < end,
                                 OrderHeader.status == 'COMPLETED')
    if location_id:
        q = q.filter(OrderHeader.location_id == location_id)
    orders = q.all()
    by_order = {o.id: o for o in orders}
    for o in orders:
        s = slot(o.created_at + LOCAL_OFFSET, o.location_id)
        s['orders'] += 1
        s['gross_sales'] += float(o.total_amount or 0.0)
        s['discounts'] += float(o.discount_amount or 0.0)
        s['credit_issued'] += float(o.credit_amount or 0.0)
    if by_order:
        ids = list(by_order)
        for i in range(0, len(ids), 500):       # SQLite caps the number of bound parameters
            for line in OrderLine.query.filter(OrderLine.order_id.in_(ids[i:i + 500])).all():
                o = by_order[line.order_id]
                s = slot(o.created_at + LOCAL_OFFSET, o.location_id)
                if str(line.unit_type or '').upper() != 'KG SERVICE':
                    s['kg_sold'] += _line_kg(line)
                s['cogs'] += _line_kg(line) * float(line.unit_cost_per_kg or 0.0)

    rq = SalesRefund.query.filter(SalesRefund.created_at >= start, SalesRefund.created_at < end)
    if location_id:
        rq = rq.filter(SalesRefund.location_id == location_id)
    for r in rq.all():
        slot(r.created_at + LOCAL_OFFSET, r.location_id)['refunds'] += float(r.amount or 0.0)

    vq = OrderHeader.query.filter(OrderHeader.voided_at >= start, OrderHeader.voided_at < end,
                                  OrderHeader.status == 'VOIDED')
    if location_id:
        vq = vq.filter(OrderHeader.location_id == location_id)
    for o in vq.all():
        s = slot(o.voided_at + LOCAL_OFFSET, o.location_id)
        s['voided_orders'] += 1
        s['voided_value'] += float((o.total_amount or 0.0) - (o.discount_amount or 0.0))

    for s in out.values():
        s['net_sales'] = s['gross_sales'] - s['discounts']
        s['gross_profit'] = s['net_sales'] - s['cogs']
        for k in ('kg_sold', 'gross_sales', 'discounts', 'net_sales', 'cogs', 'gross_profit', 'credit_issued',
                  'refunds', 'voided_value'):
            s[k] = round(s[k], 2)
    return out


def rebuild_daily_summary(first, last, location_id=None, commit=True):
    """Recompute and store summary rows for first..last. Days with no activity get no row (and an old row for a
    day whose sales were all cancelled is removed)."""
    if last < first:
        raise ValueError('The end date is before the start date.')
    if (last - first).days > 400:
        raise ValueError('Rebuild at most 400 days at a time.')
    computed = _summarise_days(first, last, location_id)
    existing_q = DailySummary.query.filter(DailySummary.day >= first, DailySummary.day <= last)
    if location_id:
        existing_q = existing_q.filter(DailySummary.location_id == location_id)
    existing = {(r.day, r.location_id): r for r in existing_q.all()}
    now = datetime.utcnow()
    for key, vals in computed.items():
        row = existing.pop(key, None)
        if row is None:
            row = DailySummary(day=key[0], location_id=key[1])
            db.session.add(row)
        for k, v in vals.items():
            setattr(row, k, v)
        row.updated_at = now
    for stale in existing.values():
        db.session.delete(stale)
    if commit:
        db.session.commit()
    return len(computed)


def daily_summary(first, last, location_id=None):
    """Rows for first..last. Today is always recomputed live; past days come from the table and any day missing
    from it is rebuilt on the spot, so the table heals itself even if the nightly job never ran."""
    today = today_local()
    if last < first:
        raise ValueError('The end date is before the start date.')
    if (last - first).days > 400:
        raise ValueError('Ask for at most 400 days at a time.')
    if first <= today <= last:
        rebuild_daily_summary(today, today, location_id)       # today is never final, so it is always recomputed
    q = DailySummary.query.filter(DailySummary.day >= first, DailySummary.day <= last)
    if location_id:
        q = q.filter(DailySummary.location_id == location_id)
    have = {(r.day, r.location_id) for r in q.all()}
    past_last = min(last, today - timedelta(days=1))
    if past_last >= first:
        covered_days = {d for d, _ in have}
        missing = [first + timedelta(days=i) for i in range((past_last - first).days + 1)
                   if (first + timedelta(days=i)) not in covered_days]
        if missing:
            # A day with no rows is either genuinely quiet or never built. Rebuilding is cheap and settles it.
            rebuild_daily_summary(min(missing), max(missing), location_id)
    q = DailySummary.query.filter(DailySummary.day >= first, DailySummary.day <= last)
    if location_id:
        q = q.filter(DailySummary.location_id == location_id)
    names = {l.id: l.name for l in Location.query.all()}
    rows = [dict(day=r.day.isoformat(), location_id=r.location_id, outlet=names.get(r.location_id, ''),
                 orders=r.orders, kg_sold=r.kg_sold, gross_sales=r.gross_sales, discounts=r.discounts,
                 net_sales=r.net_sales, cogs=r.cogs, gross_profit=r.gross_profit,
                 margin_pct=round(100 * r.gross_profit / r.net_sales, 1) if r.net_sales else None,
                 credit_issued=r.credit_issued, refunds=r.refunds, voided_orders=r.voided_orders,
                 voided_value=r.voided_value) for r in q.order_by(DailySummary.day, DailySummary.location_id).all()]
    return rows


def _totals(rows):
    t = {k: round(sum(r[k] for r in rows), 2) for k in
         ('orders', 'kg_sold', 'gross_sales', 'discounts', 'net_sales', 'cogs', 'gross_profit', 'credit_issued',
          'refunds', 'voided_orders', 'voided_value')}
    t['margin_pct'] = round(100 * t['gross_profit'] / t['net_sales'], 1) if t['net_sales'] else None
    return t


def _pct_change(now_value, before):
    if before in (None, 0) or now_value is None:
        return None
    return round(100 * (now_value - before) / abs(before), 1)


def period_compare(location_id=None):
    """This week vs last week and this month vs last month (Monday-start weeks), to the same point in the period."""
    today = today_local()
    this_week = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    last_month_start = last_month_end.replace(day=1)
    days_in = (today - month_start).days
    spans = {
        'this_week': (this_week, today),
        'last_week_same_days': (this_week - timedelta(days=7), today - timedelta(days=7)),
        'this_month': (month_start, today),
        'last_month_same_days': (last_month_start, min(last_month_start + timedelta(days=days_in), last_month_end)),
    }
    out = {k: _totals(daily_summary(a, b, location_id)) for k, (a, b) in spans.items()}
    out['week_change_pct'] = {k: _pct_change(out['this_week'][k], out['last_week_same_days'][k])
                              for k in ('net_sales', 'gross_profit', 'kg_sold', 'orders')}
    out['month_change_pct'] = {k: _pct_change(out['this_month'][k], out['last_month_same_days'][k])
                               for k in ('net_sales', 'gross_profit', 'kg_sold', 'orders')}
    out['spans'] = {k: [a.isoformat(), b.isoformat()] for k, (a, b) in spans.items()}
    return out


# --------------------------------------------------------------------------------------------------
# 3. Outlet comparison
# --------------------------------------------------------------------------------------------------

def outlet_comparison(days=30):
    days = max(1, min(int(days), 365))
    today = today_local()
    cur_first = today - timedelta(days=days - 1)
    prev_last = cur_first - timedelta(days=1)
    prev_first = prev_last - timedelta(days=days - 1)
    current = daily_summary(cur_first, today)
    previous = daily_summary(prev_first, prev_last)
    start, end = day_window_utc(cur_first, today)
    transfers = InventoryTransfer.query.filter(InventoryTransfer.created_at >= start, InventoryTransfer.created_at < end).all()
    rows = []
    for loc in Location.query.order_by(Location.name).all():
        mine = [r for r in current if r['location_id'] == loc.id]
        before = [r for r in previous if r['location_id'] == loc.id]
        cur, prev = _totals(mine), _totals(before)
        stock_rows = LocationStock.query.filter_by(location_id=loc.id).all()
        stock_value = round(sum(max(0.0, r.quantity_kg or 0.0) * max(0.0, r.unit_cost_per_kg or 0.0) for r in stock_rows), 2)
        incoming = [t for t in transfers if t.to_location_id == loc.id]
        sent_kg = sum(t.quantity_kg or 0.0 for t in incoming)
        short_kg = sum(t.shortfall_quantity_kg or 0.0 for t in incoming)
        short_value = sum((t.shortfall_quantity_kg or 0.0) * (t.unit_cost_per_kg or 0.0) for t in incoming)
        rows.append(dict(
            location_id=loc.id, outlet=loc.name, type=loc.location_type or '', **cur,
            avg_sale=round(cur['net_sales'] / cur['orders'], 2) if cur['orders'] else None,
            credit_share_pct=round(100 * cur['credit_issued'] / cur['gross_sales'], 1) if cur['gross_sales'] else None,
            net_sales_change_pct=_pct_change(cur['net_sales'], prev['net_sales']),
            gross_profit_change_pct=_pct_change(cur['gross_profit'], prev['gross_profit']),
            previous_net_sales=prev['net_sales'], stock_value=stock_value,
            transfers_in_kg=round(sent_kg, 2), transfer_shortfall_kg=round(short_kg, 2),
            transfer_shortfall_value=round(short_value, 2),
            transfer_shortfall_pct=round(100 * short_kg / sent_kg, 2) if sent_kg else None))
    return dict(days=days, period=[cur_first.isoformat(), today.isoformat()],
                previous_period=[prev_first.isoformat(), prev_last.isoformat()], outlets=rows)


# --------------------------------------------------------------------------------------------------
# 4. Ingredient costs, repricing alerts and formula cost trend
# --------------------------------------------------------------------------------------------------

def _receipt_history():
    """{ingredient_id: [(received_date, landed_cost_per_kg, supplier_id), ...]} oldest first, from posted receipts."""
    rows = (db.session.query(GoodsReceiptLine.ingredient_id, GoodsReceiptNote.received_date,
                             GoodsReceiptLine.landed_cost_per_kg, GoodsReceiptNote.supplier_id)
            .join(GoodsReceiptNote, GoodsReceiptNote.id == GoodsReceiptLine.grn_id)
            .filter(GoodsReceiptLine.landed_cost_per_kg.isnot(None), GoodsReceiptLine.landed_cost_per_kg > 0,
                    GoodsReceiptLine.qty_accepted > 0)
            .order_by(GoodsReceiptNote.received_date, GoodsReceiptLine.id).all())
    out = defaultdict(list)
    for ing_id, when, cost, supplier_id in rows:
        out[ing_id].append((when, float(cost), supplier_id))
    return out


def _stock_average_costs():
    """Quantity-weighted stock cost per ingredient across outlets; falls back to the item's own cost."""
    qty, value = defaultdict(float), defaultdict(float)
    for r in LocationStock.query.all():
        q = max(0.0, r.quantity_kg or 0.0)
        qty[r.ingredient_id] += q
        value[r.ingredient_id] += q * max(0.0, r.unit_cost_per_kg or 0.0)
    return {i: value[i] / qty[i] for i in qty if qty[i] > 0}


def ingredient_cost_picture(item, history, stock_avg):
    """Everything we know about one item's cost per kg, and the one number repricing should use."""
    receipts = history.get(item.id, [])
    latest = receipts[-1][1] if receipts else None
    previous = receipts[-2][1] if len(receipts) > 1 else None
    cutoff = datetime.utcnow() - timedelta(days=90)
    recent_before_latest = [c for when, c, _ in receipts[:-1] if when and when >= cutoff]
    avg_90 = sum(recent_before_latest) / len(recent_before_latest) if recent_before_latest else None
    manual = float(item.manual_cost_per_kg) if (item.manual_cost_per_kg or 0) > 0 else None
    stock_cost = stock_avg.get(item.id) or (float(item.cost_per_kg) if (item.cost_per_kg or 0) > 0 else None)
    if manual is not None:
        replacement, source = manual, 'MANUAL'
    elif latest is not None:
        replacement, source = latest, 'LAST_RECEIPT'
    elif stock_cost is not None:
        replacement, source = stock_cost, 'STOCK_AVERAGE'
    else:
        replacement, source = None, 'NONE'
    base = previous if previous is not None else avg_90
    return dict(id=item.id, name=item.name, category=item.category or '',
                stock_cost=round(stock_cost, 2) if stock_cost is not None else None,
                last_receipt_cost=round(latest, 2) if latest is not None else None,
                last_receipt_date=(receipts[-1][0] + LOCAL_OFFSET).strftime('%Y-%m-%d') if receipts and receipts[-1][0] else '',
                previous_receipt_cost=round(previous, 2) if previous is not None else None,
                avg_90d_before_last=round(avg_90, 2) if avg_90 is not None else None,
                change_vs_previous_pct=_pct_change(latest, base) if latest is not None else None,
                manual_cost=round(manual, 2) if manual is not None else None, manual_note=item.manual_cost_note or '',
                replacement_cost=round(replacement, 2) if replacement is not None else None, replacement_source=source)


def cost_board():
    history, stock_avg = _receipt_history(), _stock_average_costs()
    items = FeedIngredient.query.filter(FeedIngredient.category != 'Milling Service').order_by(FeedIngredient.name).all()
    return [ingredient_cost_picture(i, history, stock_avg) for i in items]


def _round_up(value, step):
    return float(math.ceil(round(value / step, 6)) * step)


def _formula_output_items():
    """formula_id -> finished item, from the latest production run of each formula; falls back to a name match."""
    mapping = {}
    for run in ProductionRun.query.filter(ProductionRun.formula_id.isnot(None)).order_by(ProductionRun.created_at).all():
        mapping[run.formula_id] = run.output_ingredient_id
    by_name = {i.name.strip().lower(): i.id for i in FeedIngredient.query.filter_by(category='Finished Feed').all()}
    out = {}
    for f in SavedFormula.query.all():
        out[f.id] = mapping.get(f.id) or by_name.get((f.name or '').strip().lower())
    return out


def repricing_report(min_rise_pct=3.0, target_margin_pct=None):
    """For every finished feed with a saved formula: what it costs to make TODAY at replacement prices, the margin
    at the current shelf price, and the price that restores the target margin.

    Cost per kg of finished feed = (sum of inclusion % x replacement cost of each ingredient) / (1 - average batch loss)
    + conversion cost per kg. Replacement cost is the admin's manual cost if set, else the last receipt's landed cost,
    else the stock average. Pack (bag) prices keep their current discount against the per-kg price.
    """
    target = TARGET_MARGIN_PCT if target_margin_pct is None else float(target_margin_pct)
    history, stock_avg = _receipt_history(), _stock_average_costs()
    all_items = {i.id: i for i in FeedIngredient.query.all()}
    pictures = {i.id: ingredient_cost_picture(i, history, stock_avg) for i in all_items.values()
                if (i.category or '').startswith('Raw')}
    out_items = _formula_output_items()
    packs = defaultdict(list)
    for p in ItemPrice.query.all():
        packs[p.ingredient_id].append(p)
    runs = defaultdict(list)
    for r in ProductionRun.query.order_by(ProductionRun.created_at.desc()).all():
        runs[r.output_ingredient_id].append(r)

    products, unmapped = [], []
    for f in SavedFormula.query.order_by(SavedFormula.name).all():
        out_id = out_items.get(f.id)
        out_item = all_items.get(out_id) if out_id else None
        total_pct = sum(l.pct or 0.0 for l in f.lines)
        if not out_item:
            unmapped.append(f.name)
            continue
        if total_pct <= 0:
            continue
        unpriced, ingredient_cost, booked_ingredient_cost, drivers = [], 0.0, 0.0, []
        for l in f.lines:
            pic = pictures.get(l.ingredient_id)
            share = (l.pct or 0.0) / total_pct
            if not pic or pic['replacement_cost'] is None:
                unpriced.append(all_items[l.ingredient_id].name if l.ingredient_id in all_items else '?')
                continue
            booked = pic['stock_cost'] if pic['stock_cost'] is not None else pic['replacement_cost']
            ingredient_cost += share * pic['replacement_cost']
            booked_ingredient_cost += share * booked
            drivers.append(dict(ingredient=pic['name'], inclusion_pct=round(100 * share, 2),
                                replacement_cost=pic['replacement_cost'], booked_cost=round(booked, 2),
                                source=pic['replacement_source'],
                                effect_on_feed_per_kg=round(share * (pic['replacement_cost'] - booked), 2)))
        drivers.sort(key=lambda d: -abs(d['effect_on_feed_per_kg']))
        recent = runs.get(out_item.id, [])[:5]
        avg_loss = (sum(r.loss_pct or 0.0 for r in recent) / len(recent)) if recent else 0.0
        avg_loss = min(max(avg_loss, 0.0), 30.0)
        if (out_item.manual_cost_per_kg or 0) > 0:
            conversion, conversion_source = float(out_item.manual_cost_per_kg), 'ITEM_MANUAL'
        elif recent and (recent[0].conversion_cost_per_kg or 0) > 0:
            conversion, conversion_source = float(recent[0].conversion_cost_per_kg), 'LAST_BATCH'
        else:
            conversion, conversion_source = 0.0, 'NONE'
        yield_factor = 1.0 / (1.0 - avg_loss / 100.0)
        cost_now = ingredient_cost * yield_factor + conversion
        cost_booked = (out_item.cost_per_kg or 0.0) or None
        price = float(out_item.retail_price_per_kg or 0.0)
        margin = round(100 * (price - cost_now) / price, 1) if price > 0 and cost_now > 0 else None
        suggested = _round_up(cost_now / (1 - target / 100.0), 1.0) if cost_now > 0 else None
        if unpriced:
            status = 'INCOMPLETE'
        elif price <= 0:
            status = 'NO_PRICE'
        elif margin is not None and margin < target:
            status = 'RAISE_PRICE'
        elif cost_booked and cost_now > cost_booked * (1 + min_rise_pct / 100.0):
            status = 'COST_RISING'
        else:
            status = 'OK'
        pack_rows = []
        if suggested and price > 0:
            for p in sorted(packs.get(out_item.id, []), key=lambda x: x.pack_kg):
                ratio = p.price / (price * p.pack_kg) if price * p.pack_kg else 1.0
                new_pack = _round_up(suggested * p.pack_kg * ratio, 10.0)
                pack_rows.append(dict(pack_kg=p.pack_kg, current_price=round(p.price, 2),
                                      current_per_kg=round(p.price / p.pack_kg, 2),
                                      margin_now_pct=round(100 * (p.price / p.pack_kg - cost_now) / (p.price / p.pack_kg), 1) if cost_now > 0 else None,
                                      suggested_price=new_pack, suggested_per_kg=round(new_pack / p.pack_kg, 2)))
        products.append(dict(
            item_id=out_item.id, product=out_item.name, formula=f.name, status=status,
            cost_per_kg_now=round(cost_now, 2), ingredient_cost_per_kg=round(ingredient_cost * yield_factor, 2),
            conversion_cost_per_kg=round(conversion, 2), conversion_source=conversion_source,
            avg_batch_loss_pct=round(avg_loss, 2), booked_cost_per_kg=round(cost_booked, 2) if cost_booked else None,
            cost_change_vs_booked_pct=_pct_change(cost_now, cost_booked) if cost_booked else None,
            price_per_kg=round(price, 2), margin_now_pct=margin, target_margin_pct=target,
            suggested_price_per_kg=suggested,
            price_change_needed=round(suggested - price, 2) if suggested and price > 0 else None,
            packs=pack_rows, unpriced_ingredients=unpriced, drivers=drivers[:5]))
    order = {'RAISE_PRICE': 0, 'INCOMPLETE': 1, 'NO_PRICE': 2, 'COST_RISING': 3, 'OK': 4}
    products.sort(key=lambda p: (order.get(p['status'], 9), p['margin_now_pct'] if p['margin_now_pct'] is not None else 999))

    rising = [p for p in pictures.values()
              if p['change_vs_previous_pct'] is not None and p['change_vs_previous_pct'] >= min_rise_pct]
    rising.sort(key=lambda p: -p['change_vs_previous_pct'])
    used_in = defaultdict(list)
    for f in SavedFormula.query.all():
        tp = sum(l.pct or 0.0 for l in f.lines) or 1.0
        for l in f.lines:
            used_in[l.ingredient_id].append(dict(formula=f.name, inclusion_pct=round(100 * (l.pct or 0) / tp, 2)))
    for p in rising:
        p['used_in'] = used_in.get(p['id'], [])
    return dict(target_margin_pct=target, min_rise_pct=min_rise_pct,
                needs_action=sum(1 for p in products if p['status'] in ('RAISE_PRICE', 'NO_PRICE')),
                products=products, rising_ingredients=rising, formulas_without_output_item=unmapped)


def formula_cost_trend(formula_name=None, days=365):
    """Cost per kg of each finished batch, oldest first: ingredients, conversion and total, with the change from the
    previous batch of the same formula. Shows whether the cost of making a feed is drifting."""
    since = datetime.utcnow() - timedelta(days=max(1, min(int(days), 1500)))
    q = ProductionRun.query.filter(ProductionRun.created_at >= since)
    if formula_name:
        q = q.filter(db.func.lower(ProductionRun.formula_name) == formula_name.strip().lower())
    names = {i.id: i for i in FeedIngredient.query.filter_by(category='Finished Feed').all()}
    series = defaultdict(list)
    for r in q.order_by(ProductionRun.created_at, ProductionRun.id).all():
        out_kg = r.actual_output_kg or 0.0
        if out_kg <= 0:
            continue
        ingredient = ((r.total_input_cost or 0.0) - (r.loss_cost or 0.0)) / out_kg
        conversion = (r.conversion_cost_total or 0.0) / out_kg
        total = r.output_cost_per_kg if r.output_cost_per_kg is not None else ingredient + conversion
        prev = series[r.formula_name][-1]['cost_per_kg'] if series[r.formula_name] else None
        series[r.formula_name].append(dict(
            date=(r.created_at + LOCAL_OFFSET).strftime('%Y-%m-%d'), batch_no=r.batch_no, output_kg=round(out_kg, 1),
            ingredient_cost_per_kg=round(ingredient, 2), conversion_cost_per_kg=round(conversion, 2),
            cost_per_kg=round(total, 2), loss_pct=round(r.loss_pct or 0.0, 2), change_vs_previous_pct=_pct_change(total, prev)))
    out = []
    for name, points in series.items():
        first, last = points[0]['cost_per_kg'], points[-1]['cost_per_kg']
        out.append(dict(formula=name, batches=len(points), first_cost_per_kg=first, latest_cost_per_kg=last,
                        change_since_first_pct=_pct_change(last, first), points=points))
    out.sort(key=lambda s: s['formula'].lower())
    return dict(days=days, formulas=out)


def ingredient_price_trend(item_id, limit=36):
    history = _receipt_history().get(item_id, [])[-limit:]
    suppliers = {s.id: s.name for s in Supplier.query.all()}
    pts, prev = [], None
    for when, cost, supplier_id in history:
        pts.append(dict(date=(when + LOCAL_OFFSET).strftime('%Y-%m-%d') if when else '', landed_cost_per_kg=round(cost, 2),
                        supplier=suppliers.get(supplier_id, ''), change_vs_previous_pct=_pct_change(cost, prev)))
        prev = cost
    return pts
