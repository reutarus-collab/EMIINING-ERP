"""Carve ONE outlet (e.g. Kambi ya Moto) out of the shared database into its own database.

The source database is opened read-only and never changed. The output is a pruned COPY that
contains only that outlet's sales, stock, tills, customers, expenses and ledger entries, so it can
run as its own instance with its own owner, users and PINs.

    python scripts/split_outlet.py --source emining_erp.db --outlet KYM-01 --out kambi.db
    python scripts/split_outlet.py --source emining_erp.db --outlet KYM-01 --out kambi.db \
        --stock-funding payable --supplier "Emining Feeds"

Read the REPORT it prints before trusting the output. The general ledger carries no outlet tag, so
every journal is assigned to an outlet through the record that created it. Journals that cannot be
assigned are listed, left OUT of the new database, and need a human decision.

--stock-funding decides what happened to the stock the outlet received from the factory (transfers
post no ledger entry, so the outlet's inventory account is short by exactly that amount):
  payable  the outlet owes the factory for it (supplier "Emining Feeds" + a payable of that amount)
  capital  the owner put it in as capital (credit to account 3000)
Without the flag the script only reports the gap and posts nothing.
"""
import argparse
import os
import shutil
import sqlite3
import sys
import uuid
from collections import defaultdict


def q(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()


def has_table(conn, name):
    return bool(q(conn, "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)))


def has_col(conn, table, col):
    return any(r[1] == col for r in q(conn, f'PRAGMA table_info({table})'))


def delete(conn, table, where, args=()):
    if not has_table(conn, table):
        return 0
    return conn.execute(f'DELETE FROM {table} WHERE {where}', args).rowcount


def lookup(conn, table, key_col, val_col):
    if not has_table(conn, table) or not has_col(conn, table, val_col):
        return {}
    return {r[0]: r[1] for r in q(conn, f'SELECT {key_col}, {val_col} FROM {table}')}


def supplier_outlets(conn):
    """supplier id -> set of outlet ids it has delivered to or been owed for (from goods receipts)."""
    out = defaultdict(set)
    if not has_table(conn, 'goods_receipt_notes'):
        return out
    po_loc = {}
    for po_id, sid, loc in q(conn, 'SELECT po_header_id, supplier_id, location_id FROM goods_receipt_notes'):
        po_loc[po_id] = loc
        out[sid].add(loc)
    if has_table(conn, 'supplier_txns'):
        for sid, po_id in q(conn, "SELECT supplier_id, po_id FROM supplier_txns WHERE kind='PURCHASE'"):
            out[sid].add(po_loc.get(po_id))      # a transport payee is tied to the receipt it was paid for
    return out


def resolve_journals(conn):
    """(transaction_ref, source_type) -> outlet id, or None when it cannot be told."""
    by_id = lambda t: lookup(conn, t, 'id', 'location_id')                     # noqa: E731
    orders, pays = by_id('order_headers'), by_id('customer_payments')
    debts, tills = by_id('customer_debt_entries'), by_id('till_sessions')
    milling, prod = by_id('internal_milling_runs'), by_id('production_runs')
    batches = lookup(conn, 'production_runs', 'batch_no', 'location_id')
    suppliers = supplier_outlets(conn)
    owner, equip = by_id('owner_withdrawals'), by_id('equipment_purchases')
    transfers = lookup(conn, 'inventory_transfers', 'id', 'to_location_id')      # a shortfall is the receiver's loss
    exp = lookup(conn, 'operating_expenses', 'reference', 'location_id')
    grn = lookup(conn, 'goods_receipt_notes', 'grn_number', 'location_id')
    moves = {}
    if has_table(conn, 'stock_movements'):
        moves = {r[0]: r[1] for r in q(conn, 'SELECT reference_id, location_id FROM stock_movements '
                                             "WHERE movement_type='STOCK_ADJUSTMENT'")}
    by_source = {'POS': orders, 'SALES_REFUND': orders, 'SALES_RETURN': orders, 'SALE_VOID': orders, 'DEBT_REPAYMENT': pays,
                 'OPENING_DEBT': debts, 'TILL_OVER_SHORT': tills, 'TILL_CASH_MOVEMENT': tills,
                 'OWN_MILLING': milling, 'OWNER_WITHDRAWAL': owner,
                 'EQUIPMENT_PURCHASE': equip, 'TRANSFER_SHORTFALL': transfers}
    result = {}
    for ref, src, sid in q(conn, 'SELECT DISTINCT transaction_ref, source_type, source_id FROM general_ledger_entries'):
        loc = None
        if src in by_source:
            loc = by_source[src].get(sid)
        elif src in ('PRODUCTION', 'PRODUCTION_LOSS'):
            loc = batches.get(ref) or prod.get(sid)
        elif src == 'SUPPLIER_PAYMENT':
            # a payment belongs to an outlet only when that supplier has dealt with no other outlet
            outlets = suppliers.get(sid, set())
            loc = next(iter(outlets)) if len(outlets) == 1 else None
        elif src == 'OPERATING_EXPENSE':
            loc = exp.get(ref)
        elif src == 'STOCK_ADJUSTMENT':
            loc = moves.get(ref)
        elif src in ('PURCHASE', 'TRANSPORT'):
            loc = grn.get(ref[:-4] if ref.endswith('-TRN') else ref)
        # Anything unknown stays None and is listed in the report.
        result[(ref, src)] = loc
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--source', required=True)
    ap.add_argument('--outlet', required=True, help='outlet code to keep, e.g. KYM-01')
    ap.add_argument('--out', required=True, help='new database file (must not exist)')
    ap.add_argument('--stock-funding', choices=('payable', 'capital'))
    ap.add_argument('--supplier', default='Emining Feeds', help='supplier name for --stock-funding payable')
    ap.add_argument('--fresh', action='store_true',
                    help='start the ledger clean: keep sales, stock and customer history, drop every old journal and post ONE '
                         'opening balance (stock, debtors, counted cash, supplier balances you name with --owed)')
    ap.add_argument('--owed', action='append', default=[], metavar='NAME=AMOUNT',
                    help='with --fresh: what the outlet owes a supplier at cutover, e.g. --owed "Melvin cherop=13523" '
                         '--owed "PATO MAIZE=292600". Repeat per supplier.')
    ap.add_argument('--reclass-supplier', metavar='NAME',
                    help='goods this supplier delivered here that were booked as paid from cash/M-Pesa/bank but where no '
                         'money moved: move them to "owed to the supplier" (e.g. --reclass-supplier "Emining feeds")')
    ap.add_argument('--write-off-variance', action='store_true',
                    help='after the opening journal, book any remaining stock-versus-ledger difference to 5100 (loss) or 5400 (gain)')
    ap.add_argument('--set-balance', action='append', default=[], metavar='ACCOUNT=AMOUNT',
                    help='true opening balance of a cash account, e.g. --set-balance 1000=15000 --set-balance 1020=40000. '
                         'A balancing journal is posted against capital (3000). Repeat per account.')
    ap.add_argument('--drop-formulas', action='store_true',
                    help='leave saved formulas and recipe tables out (your recipes are not the investor\'s)')
    args = ap.parse_args()

    if os.path.exists(args.out):
        sys.exit(f'Stopped: {args.out} already exists. Nothing changed.')
    if not os.path.exists(args.source):
        sys.exit(f'Stopped: {args.source} not found.')

    src = sqlite3.connect(f'file:{os.path.abspath(args.source)}?mode=ro', uri=True)
    dst = sqlite3.connect(args.out)
    src.backup(dst)                      # consistent snapshot, even while the live app is writing
    src.close()
    dst.row_factory = None

    rows = q(dst, 'SELECT id, name, code FROM locations')
    keep = next((r for r in rows if (r[2] or '').upper() == args.outlet.upper()), None)
    if not keep:
        dst.close(); os.remove(args.out)
        sys.exit(f'Stopped: no outlet with code {args.outlet}. Outlets: ' + ', '.join(f'{r[2]}' for r in rows))
    kid, kname = keep[0], keep[1]
    other_ids = [r[0] for r in rows if r[0] != kid]
    report = []

    # ---- 1. ledger: decide whose every journal is, BEFORE anything is deleted --------------------
    sup_map = supplier_outlets(dst)
    keep_suppliers = {sid for sid, outs in sup_map.items() if kid in outs}
    shared_suppliers = {sid for sid in keep_suppliers if len(sup_map[sid]) > 1}
    journals = resolve_journals(dst)
    mine = {k for k, v in journals.items() if v == kid}
    theirs = {k for k, v in journals.items() if v is not None and v != kid}
    old_pl = defaultdict(float)
    for ref_, src_, acct_, d_, c_ in q(dst, 'SELECT transaction_ref, source_type, account_code, debit, credit FROM general_ledger_entries'):
        if (ref_, src_) in mine and acct_ >= '4000':
            old_pl[acct_] += (c_ or 0) - (d_ or 0)
    unassigned = sorted(k for k, v in journals.items() if v is None)
    for ref, src_type in list(theirs) + unassigned:
        dst.execute('DELETE FROM general_ledger_entries WHERE transaction_ref=? AND source_type IS ?', (ref, src_type))
    if args.fresh:
        report.append('Old journals: all set aside (fresh start). Sales, stock and customer history are kept.')
    else:
        report.append(f'Ledger journals kept for {kname}: {len(mine)}; other outlets: {len(theirs)} (removed); '
                      f'unassignable: {len(unassigned)} (removed, listed below)')

    # ---- 2. outlet-owned rows ---------------------------------------------------------------------
    ph = ','.join('?' * len(other_ids)) or 'NULL'
    gone = {}

    def prune_children(parent, child, fk):
        if has_table(dst, parent) and has_table(dst, child):
            return delete(dst, child, f'{fk} IN (SELECT id FROM {parent} WHERE location_id IN ({ph}))', other_ids)
        return 0

    prune_children('order_headers', 'order_lines', 'order_id')
    prune_children('order_headers', 'payment_splits', 'order_id')
    prune_children('sales_refunds', 'sales_refund_lines', 'refund_id')
    prune_children('production_runs', 'production_run_lines', 'production_run_id')
    if has_table(dst, 'till_sessions') and has_table(dst, 'till_cash_movements'):
        delete(dst, 'till_cash_movements',
               f'till_session_id IN (SELECT id FROM till_sessions WHERE location_id IN ({ph}))', other_ids)
    # purchasing: PO headers keep the outlet as text
    delete(dst, 'purchase_order_lines',
           'po_header_id IN (SELECT id FROM purchase_order_headers WHERE CAST(location_id AS TEXT) != ?)', (str(kid),))
    delete(dst, 'purchase_order_headers', 'CAST(location_id AS TEXT) != ?', (str(kid),))
    delete(dst, 'goods_receipt_lines',
           f'grn_id IN (SELECT id FROM goods_receipt_notes WHERE location_id IN ({ph}))', other_ids)
    for table in ('order_headers', 'till_sessions', 'customer_payments', 'customer_debt_entries', 'sales_refunds',
                  'stock_movements', 'location_stocks', 'operating_expenses', 'owner_withdrawals',
                  'equipment_purchases', 'milling_runs', 'internal_milling_runs', 'production_runs',
                  'goods_receipt_notes', 'daily_summaries', 'app_users'):
        gone[table] = delete(dst, table, f'location_id IN ({ph})', other_ids)
    # transfers and their receipts: history of stock that arrived is carried by stock_movements
    if has_table(dst, 'inventory_transfer_receipts'):
        delete(dst, 'inventory_transfer_receipts', 'transfer_id IN (SELECT id FROM inventory_transfers)')
    transfers_in = 0.0
    if has_table(dst, 'inventory_transfers'):
        transfers_in = q(dst, 'SELECT COALESCE(SUM(CASE WHEN received_quantity_kg > 0 THEN received_quantity_kg ELSE quantity_kg END '
                              '* unit_cost_per_kg), 0) FROM inventory_transfers WHERE to_location_id=?', (kid,))[0][0]
    delete(dst, 'inventory_transfers', '1=1')
    delete(dst, 'idempotency_keys', '1=1')

    # ---- 3. customers: the outlet's own, plus unassigned ones that traded here --------------------
    traded_here = set()
    for table in ('order_headers', 'customer_payments', 'customer_debt_entries'):
        col = 'customer_id'
        if has_table(dst, table):
            traded_here |= {r[0] for r in q(dst, f'SELECT DISTINCT {col} FROM {table}') if r[0] is not None}
    removed_customers, ambiguous = 0, []
    for cid, name, loc, bal in q(dst, 'SELECT id, name, location_id, current_balance FROM customers'):
        if loc == kid or (loc is None and cid in traded_here):
            if loc is None:
                ambiguous.append((cid, name, bal))
                dst.execute('UPDATE customers SET location_id=? WHERE id=?', (kid, cid))
            continue
        dst.execute('DELETE FROM customers WHERE id=?', (cid,))
        removed_customers += 1
    report.append(f'Customers removed (other outlets / never traded here): {removed_customers}')
    if ambiguous:
        report.append('REVIEW: customers with no outlet who traded here were assigned to this outlet. Their stored '
                      'balance may include other outlets\' activity:')
        report += [f'    #{c} {n}  balance {b}' for c, n, b in ambiguous]

    # ---- 4. suppliers belong to the old books; formulas are optional ------------------------------
    ks = ','.join(str(int(x)) for x in keep_suppliers) or 'NULL'
    delete(dst, 'supplier_txns', f'supplier_id NOT IN ({ks})')
    delete(dst, 'suppliers', f'id NOT IN ({ks})')
    for sid in ([] if args.fresh else sorted(shared_suppliers)):
        # their payments cannot be split by outlet; keep only the purchases made here
        names = lookup(dst, 'suppliers', 'id', 'name')
        report.append(f'REVIEW: supplier #{sid} {names.get(sid, "")} also served other outlets. Its purchases here '
                      'are kept; its payments could not be split and are NOT in this database, so it shows as owed.')
        po_here = [r[0] for r in q(dst, 'SELECT po_header_id FROM goods_receipt_notes WHERE supplier_id=?', (sid,))]
        pos = ','.join(str(int(x)) for x in po_here) or 'NULL'
        delete(dst, 'supplier_txns', f"supplier_id={int(sid)} AND (kind='PAYMENT' OR po_id NOT IN ({pos}))")
    if not args.fresh:
        report.append(f'Suppliers kept: {len(keep_suppliers)} (those this outlet bought from)')
    if args.drop_formulas:
        for table in ('saved_formula_lines', 'saved_formulas', 'ingredient_nutrients', 'animal_requirements'):
            delete(dst, table, '1=1')
    delete(dst, 'locations', f'id IN ({ph})', other_ids)
    delete(dst, 'cash_walk_openings', '1=1')

    # ---- FRESH START: one opening balance replaces the whole old ledger ---------------------------
    if args.fresh:
        stock_value = q(dst, 'SELECT COALESCE(SUM(quantity_kg * unit_cost_per_kg), 0) FROM location_stocks')[0][0]
        debtors = q(dst, 'SELECT COALESCE(SUM(current_balance), 0) FROM customers')[0][0]
        cash = {}
        for item in args.set_balance:
            acct, _, amt = item.partition('=')
            cash[acct.strip()] = float(amt)
        missing = [a_ for a_ in ('1000', '1010', '1020') if a_ not in cash]
        if missing:
            report.append('WARNING: no counted balance given for ' + ', '.join(missing) + ' (treated as 0). Pass --set-balance for each.')
        owed = []
        for item in args.owed:
            name, _, amt = item.rpartition('=')
            owed.append((name.strip(), float(amt)))
        delete(dst, 'general_ledger_entries', '1=1')
        delete(dst, 'supplier_txns', '1=1')
        delete(dst, 'suppliers', '1=1')
        for name, amt in owed:
            sid = dst.execute('INSERT INTO suppliers (name) VALUES (?)', (name,)).lastrowid
            dst.execute("INSERT INTO supplier_txns (supplier_id, ref, kind, amount, method, note, created_by) "
                        "VALUES (?, 'OPENING-BALANCE', 'PURCHASE', ?, 'ON_ACCOUNT', 'Opening balance at cutover', 'split')",
                        (sid, amt))
        liabilities = round(sum(a_ for _, a_ in owed), 2)
        assets = round(stock_value + debtors + sum(cash.values()), 2)
        equity = round(assets - liabilities, 2)
        legs = [('1200', stock_value, 0.0), ('1300', debtors, 0.0)]
        legs += [(a_, v, 0.0) for a_, v in cash.items()]
        legs += [('2000', 0.0, liabilities), ('3000', max(equity, 0.0), 0.0) if equity < 0 else ('3000', 0.0, equity)]
        for acct, d_, c_ in legs:
            if abs(d_) > 0.004 or abs(c_) > 0.004:
                dst.execute('INSERT INTO general_ledger_entries (transaction_ref, account_code, debit, credit, source_type, '
                            'source_id, created_at) VALUES ("OPENING-BALANCE", ?, ?, ?, "OPENING_BALANCE", NULL, datetime("now"))',
                            (acct, round(d_, 2), round(c_, 2)))
        report.append('FRESH START: every old journal removed; one opening balance posted.')
        report.append(f'  Assets:      stock {stock_value:,.2f}   debtors {debtors:,.2f}   cash {cash.get("1000", 0):,.2f}'
                      f'   M-Pesa {cash.get("1010", 0):,.2f}   bank {cash.get("1020", 0):,.2f}   TOTAL {assets:,.2f}')
        report.append(f'  Liabilities: ' + ('   '.join(f'{n} {a_:,.2f}' for n, a_ in owed) or 'none') + f'   TOTAL {liabilities:,.2f}')
        report.append(f'  Owner equity (the balancing figure): {equity:,.2f}')
        report.append('  Old ledger for this outlet, for reference only (NOT carried): '
                      + ', '.join(f'{k}: {v:,.0f}' for k, v in sorted(old_pl.items())))
    else:
        # ---- 4b. goods booked as paid, where nothing was paid -----------------------------------------
        if args.reclass_supplier:
            row = q(dst, 'SELECT id, name FROM suppliers WHERE lower(name)=lower(?)', (args.reclass_supplier,))
            if not row:
                dst.close(); os.remove(args.out)
                sys.exit(f'Stopped: no supplier named "{args.reclass_supplier}" among this outlet\'s suppliers. Nothing written.')
            rsid, rname = row[0]
            moved = defaultdict(float)
            for grn_no, po_id in q(dst, 'SELECT grn_number, po_header_id FROM goods_receipt_notes WHERE supplier_id=?', (rsid,)):
                legs = q(dst, "SELECT id, account_code, credit FROM general_ledger_entries WHERE transaction_ref=? "
                              "AND source_type='PURCHASE' AND credit > 0 AND account_code IN ('1000','1010','1020')", (grn_no,))
                total = 0.0
                for gid, acct, amount in legs:
                    dst.execute("UPDATE general_ledger_entries SET account_code='2000' WHERE id=?", (gid,))
                    moved[acct] += amount
                    total += amount
                if total > 0.005 and not q(dst, "SELECT 1 FROM supplier_txns WHERE ref=? AND kind='PURCHASE'", (grn_no,)):
                    dst.execute("INSERT INTO supplier_txns (supplier_id, po_id, ref, kind, amount, method, note, created_by) "
                                "VALUES (?, ?, ?, 'PURCHASE', ?, 'ON_ACCOUNT', ?, 'split')",
                                (rsid, po_id, grn_no, total, 'Reclassified: delivered, no money paid'))
            names_a = {'1000': 'cash', '1010': 'M-Pesa', '1020': 'bank'}
            report.append(f'Reclassified {rname}: KSh {sum(moved.values()):,.2f} moved from paid to OWED ('
                          + ', '.join(f'{names_a[a]} {v:,.2f}' for a, v in sorted(moved.items())) + ')')

        # ---- 5. reconcile: does the ledger agree with the shelves? ------------------------------------
        stock_value = q(dst, 'SELECT COALESCE(SUM(quantity_kg * unit_cost_per_kg), 0) FROM location_stocks')[0][0]
        gl_inventory = q(dst, "SELECT COALESCE(SUM(debit - credit), 0) FROM general_ledger_entries "
                              "WHERE account_code='1200'")[0][0]
        gap = round(stock_value - gl_inventory, 2)
        report.append(f'Stock on the shelves (qty x cost): {stock_value:,.2f}   Ledger inventory (1200): {gl_inventory:,.2f}'
                      f'   GAP: {gap:,.2f}')
        # What came in by transfer posted no ledger entry. That, and only that, is what the factory is owed for.
        fund = round(transfers_in, 2) if transfers_in > 0.005 else max(gap, 0.0)
        report.append(f'Stock received by transfer from other outlets (at cost): {transfers_in:,.2f}')

        def post_pair(ref, src_type, dr, cr, amount):
            for acct, d, c in ((dr, amount, 0), (cr, 0, amount)):
                dst.execute('INSERT INTO general_ledger_entries (transaction_ref, account_code, debit, credit, source_type, '
                            'source_id, created_at) VALUES (?, ?, ?, ?, ?, NULL, datetime("now"))', (ref, acct, d, c, src_type))

        if fund > 0.005 and args.stock_funding:
            credit = '2000' if args.stock_funding == 'payable' else '3000'
            post_pair('OPEN-STOCK', 'OPENING_STOCK', '1200', credit, fund)
            if args.stock_funding == 'payable':
                found = q(dst, 'SELECT id FROM suppliers WHERE lower(name)=lower(?)', (args.supplier,))
                if found:                                   # already a supplier here: add to it, never duplicate it
                    sid = found[0][0]
                    report.append(f'Supplier "{args.supplier}" already exists (#{sid}); the opening payable is added to it.')
                else:
                    sid = dst.execute('INSERT INTO suppliers (name) VALUES (?)', (args.supplier,)).lastrowid
                dst.execute("INSERT INTO supplier_txns (supplier_id, ref, kind, amount, method, note, created_by) "
                            "VALUES (?, 'OPEN-STOCK', 'PURCHASE', ?, 'ON_ACCOUNT', "
                            "'Opening balance: stock transferred in before separation (at cost)', 'split')", (sid, fund))
            report.append(f'Opening journal posted: Dr 1200 / Cr {credit} for {fund:,.2f} ({args.stock_funding}).')
            gl_inventory += fund
        elif fund > 0.005:
            report.append('Not posted: pass --stock-funding payable|capital to book what the transfers brought in.')
        left = round(stock_value - gl_inventory, 2)
        if abs(left) > 0.005:
            if args.write_off_variance and args.stock_funding:
                if left < 0:
                    post_pair('OPEN-STOCK-VAR', 'OPENING_STOCK', '5100', '1200', -left)
                else:
                    post_pair('OPEN-STOCK-VAR', 'OPENING_STOCK', '1200', '5400', left)
                report.append(f'Stock variance written off: {left:+,.2f} ({"loss to 5100" if left < 0 else "gain to 5400"}).')
            else:
                report.append(f'REVIEW: after funding, the ledger and the shelves still differ by {left:+,.2f} '
                              f'({"ledger higher" if left < 0 else "shelves higher"}). Investigate, or pass '
                              '--write-off-variance to book it as a loss or gain.')

        # ---- 5b. cash accounts: the ledger only knows what this outlet recorded ------------------------
        wanted = {}
        for item in args.set_balance:
            acct, _, amt = item.partition('=')
            wanted[acct.strip()] = float(amt)
        for acct in ('1000', '1010', '1020'):
            bal = q(dst, 'SELECT COALESCE(SUM(debit-credit),0) FROM general_ledger_entries WHERE account_code=?', (acct,))[0][0]
            if acct in wanted:
                diff = round(wanted[acct] - bal, 2)
                if abs(diff) > 0.005:
                    ref = f'OPEN-CASH-{acct}'
                    dr, cr = (acct, '3000') if diff > 0 else ('3000', acct)
                    dst.execute('INSERT INTO general_ledger_entries (transaction_ref, account_code, debit, credit, source_type, '
                                'source_id, created_at) VALUES (?, ?, ?, 0, "OPENING_CASH", NULL, datetime("now"))', (ref, dr, abs(diff)))
                    dst.execute('INSERT INTO general_ledger_entries (transaction_ref, account_code, debit, credit, source_type, '
                                'source_id, created_at) VALUES (?, ?, 0, ?, "OPENING_CASH", NULL, datetime("now"))', (ref, cr, abs(diff)))
                    report.append(f'Account {acct}: ledger {bal:,.2f} -> set to {wanted[acct]:,.2f} (adjustment {diff:+,.2f} against capital 3000)')
            elif bal < -0.005:
                report.append(f'WARNING: account {acct} is NEGATIVE ({bal:,.2f}). A cash account cannot be below zero: money came in '
                              'that this ledger never recorded. Count the real balance and pass --set-balance '
                              f'{acct}=<amount>.')

    # ---- 6. books must balance ---------------------------------------------------------------------
    d, c = q(dst, 'SELECT COALESCE(SUM(debit),0), COALESCE(SUM(credit),0) FROM general_ledger_entries')[0]
    bad = q(dst, 'SELECT transaction_ref, source_type FROM general_ledger_entries GROUP BY transaction_ref, source_type '
                 'HAVING ABS(SUM(debit) - SUM(credit)) > 0.005')
    report.append(f'Ledger totals: debit {d:,.2f} / credit {c:,.2f}; unbalanced journals: {len(bad)}')
    users = q(dst, 'SELECT username, role FROM app_users')
    report.append('Users carried over: ' + (', '.join(f'{u} ({r})' for u, r in users) or 'NONE - create the owner with create_user.py'))
    report.append('Net cash positions (ledger): ' + ', '.join(
        f'{a}: {b:,.2f}' for a, b in q(dst, "SELECT account_code, SUM(debit-credit) FROM general_ledger_entries "
                                         "WHERE account_code IN ('1000','1010','1020','1300','2000') GROUP BY account_code")))
    dst.commit()
    dst.execute('VACUUM')
    dst.close()

    print(f'\n=== SPLIT REPORT: {kname} ({args.outlet}) -> {args.out} ===')
    for line in report:
        print(line)
    if unassigned and not args.fresh:
        print(f'\nUnassignable journals ({len(unassigned)}) - NOT in the new database:')
        for ref, src_type in unassigned[:40]:
            print(f'    {ref}  [{src_type}]')
        if len(unassigned) > 40:
            print(f'    ... and {len(unassigned) - 40} more')
    print('\nNext: set a NEW SECRET_KEY for this instance, create its owner with create_user.py, and compare this '
          'report with the live app before anyone trades on it.')


if __name__ == '__main__':
    main()
