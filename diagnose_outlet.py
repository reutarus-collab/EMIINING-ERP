"""Read-only. Explains WHY an outlet's cash accounts are negative and what its payables are made of.

    python3 scripts/diagnose_outlet.py --source ~/backups/erp-2026-12-07.db --outlet KYM-01

Changes nothing. Short enough to read on a phone screen.
"""
import argparse
import os
import sqlite3
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from split_outlet import q, has_table, resolve_journals, supplier_outlets   # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument('--source', required=True)
ap.add_argument('--outlet', required=True)
args = ap.parse_args()

conn = sqlite3.connect(f'file:{os.path.abspath(args.source)}?mode=ro', uri=True)
loc = q(conn, 'SELECT id, name FROM locations WHERE upper(code)=upper(?)', (args.outlet,))
if not loc:
    sys.exit('No such outlet.')
kid, kname = loc[0]
names = {r[0]: r[1] for r in q(conn, 'SELECT id, name FROM locations')}
journals = resolve_journals(conn)
mine = {k for k, v in journals.items() if v == kid}

print(f'=== {kname}: what drives each account ===')
by = defaultdict(lambda: defaultdict(float))
for ref, src, acct, d, c in q(conn, 'SELECT transaction_ref, source_type, account_code, debit, credit FROM general_ledger_entries'):
    if (ref, src) in mine and acct in ('1000', '1010', '1020', '2000'):
        by[acct][src] += (d or 0) - (c or 0)
for acct in ('1000', '1010', '1020', '2000'):
    rows = sorted(by[acct].items(), key=lambda kv: kv[1])
    print(f'\nAccount {acct}  net {sum(v for _, v in rows):,.0f}')
    for src, v in rows[:6]:
        print(f'   {src:<20}{v:>14,.0f}')

print('\n=== Purchases received at this outlet, by supplier ===')
sup = {r[0]: r[1] for r in q(conn, 'SELECT id, name FROM suppliers')}
grn = {r[0]: (r[1], r[2]) for r in q(conn, 'SELECT grn_number, supplier_id, location_id FROM goods_receipt_notes')}
how = defaultdict(lambda: defaultdict(float))
for ref, src, acct, d, c in q(conn, "SELECT transaction_ref, source_type, account_code, debit, credit FROM general_ledger_entries "
                                    "WHERE source_type IN ('PURCHASE')"):
    g = grn.get(ref)
    if g and g[1] == kid and acct != '1200':
        how[sup.get(g[0], f'#{g[0]}')][acct] += (c or 0) - (d or 0)
names_acct = {'2000': 'on account', '1000': 'cash', '1010': 'M-Pesa', '1020': 'bank'}
for name, parts in sorted(how.items(), key=lambda kv: -sum(kv[1].values())):
    print(f'{name[:24]:<25}' + '  '.join(f'{names_acct.get(a, a)} {v:,.0f}' for a, v in parts.items()))

print('\n=== Suppliers that also served other outlets ===')
so = supplier_outlets(conn)
for sid, outs in sorted(so.items()):
    if kid in outs and len(outs) > 1:
        bought = q(conn, "SELECT COALESCE(SUM(amount),0) FROM supplier_txns WHERE supplier_id=? AND kind='PURCHASE'", (sid,))[0][0]
        paid = q(conn, "SELECT COALESCE(SUM(amount),0) FROM supplier_txns WHERE supplier_id=? AND kind='PAYMENT'", (sid,))[0][0]
        where = ', '.join(sorted(names.get(o, '?') for o in outs if o))
        print(f'{sup.get(sid, sid)[:22]:<23} bought {bought:,.0f}  paid {paid:,.0f}  owed {bought - paid:,.0f}   at: {where}')

print('\n=== Stock moved in by transfer (at cost) ===')
if has_table(conn, 'inventory_transfers'):
    t = q(conn, 'SELECT COUNT(*), COALESCE(SUM(quantity_kg * unit_cost_per_kg),0) FROM inventory_transfers WHERE to_location_id=?', (kid,))[0]
    print(f'{t[0]} transfers, KSh {t[1]:,.0f}')
