"""Emining side of the Kambi separation: Kambi ya Moto becomes a CUSTOMER of the factory.

Mirror of `split_outlet.py --stock-funding payable`, which makes Emining a SUPPLIER in Kambi's books.
Both sides must use the same amount, or the two sets of books will never agree.

    python scripts/setup_intercompany_emining.py --amount 25000              # dry run
    python scripts/setup_intercompany_emining.py --amount 25000 --apply

Books: Dr 1300 Debtors / Cr 1200 Inventory. The stock left the factory at cost, so there is no profit
on it (transfers never posted a ledger entry, so the factory's inventory still includes it).
Run it ONCE. A second run stops because the opening journal already exists.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app                                                   # noqa: E402
from services.db import db                                            # noqa: E402
from services.ledger_service import post_gl_transaction              # noqa: E402
from services.models import Customer, CustomerDebtEntry, GeneralLedgerEntry, Location  # noqa: E402

REF = 'IC-OPEN-KAMBI'

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument('--amount', type=float, required=True, help='what Kambi owes Emining for stock received (same as the gap in the split report)')
ap.add_argument('--customer', default='Kambi ya Moto')
ap.add_argument('--phone', default='')
ap.add_argument('--credit-limit', type=float, default=None, help='defaults to the amount plus 20 percent')
ap.add_argument('--outlet', default='FAC-01', help='outlet that owns the customer record (default the factory)')
ap.add_argument('--apply', action='store_true')
args = ap.parse_args()

with app.app_context():
    outlet = Location.query.filter_by(code=args.outlet).first()
    if not outlet:
        sys.exit(f'Stopped: no outlet {args.outlet}.')
    if GeneralLedgerEntry.query.filter_by(transaction_ref=REF).first():
        sys.exit('Stopped: the opening journal already exists. Nothing changed.')
    if args.amount <= 0:
        sys.exit('Stopped: amount must be above zero.')
    existing = Customer.query.filter_by(name=args.customer).first()
    limit = args.credit_limit if args.credit_limit is not None else round(args.amount * 1.2, 2)
    print(f'Customer: {args.customer} ({"exists, will be reused" if existing else "will be created"}) at {outlet.name}')
    print(f'Opening debt: KSh {args.amount:,.2f}   Credit limit: KSh {limit:,.2f}')
    print(f'Journal {REF}: Dr 1300 / Cr 1200 for KSh {args.amount:,.2f}')
    if not args.apply:
        print('\nDry run. Nothing changed. Add --apply to post it.')
        sys.exit(0)
    cust = existing or Customer(name=args.customer, phone=args.phone or None, customer_type='WHOLESALE',
                                current_balance=0.0, credit_limit=limit, location_id=outlet.id)
    if not existing:
        db.session.add(cust)
        db.session.flush()
    cust.current_balance = round((cust.current_balance or 0.0) + args.amount, 2)
    cust.credit_limit = max(cust.credit_limit or 0.0, limit)
    entry = CustomerDebtEntry(reference=REF, customer_id=cust.id, location_id=outlet.id, amount=args.amount,
                              note='Stock supplied to Kambi before separation (at cost)', created_by='setup')
    db.session.add(entry)
    db.session.flush()
    post_gl_transaction(REF, [('1300', args.amount, 0.0), ('1200', 0.0, args.amount)], 'INTERCOMPANY_OPENING', entry.id)
    db.session.commit()
    print(f'Done. {args.customer} now owes KSh {cust.current_balance:,.2f}.')
