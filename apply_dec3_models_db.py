"""Adds the Dec 3 columns/table/account to services/models.py and services/db.py.
Safe to run twice. Finds its own anchor lines, so it works on a live copy that has drifted from GitHub.
Run from the project folder:  python3 apply_dec3_models_db.py
"""
import re, sys

def load(p):
    return open(p, encoding='utf-8').read()

def save(p, s):
    open(p, 'w', encoding='utf-8').write(s)

def insert_after(s, anchor_regex, text, marker, start=0):
    if marker in s:
        return s, 'already there'
    m = re.compile(anchor_regex, re.M).search(s, start)
    if not m:
        raise SystemExit('ANCHOR NOT FOUND: ' + anchor_regex)
    end = s.index('\n', m.end()) if '\n' in s[m.end():] else len(s)
    return s[:end + 1] + text + s[end + 1:], 'added'

# ---------------- models.py
p = 'services/models.py'
s = load(p)
s, a = insert_after(s, r'^    is_active = db\.Column\(db\.Boolean, nullable=False, default=True\)', '''    # Manual cost per kg set by an admin. Raw material: replacement cost for formula costing and repricing alerts
    # (never changes stock valuation or the ledger). Finished feed: default conversion cost per kg at production.
    manual_cost_per_kg = db.Column(db.Float)
    manual_cost_note = db.Column(db.String(200))
    manual_cost_set_at = db.Column(db.DateTime)
''', 'manual_cost_per_kg = db.Column')
s, b = insert_after(s, r'^    offline_sold_at = db\.Column\(db\.DateTime\)', '''    voided_at = db.Column(db.DateTime)                     # set when a wrong sale is cancelled (status becomes VOIDED)
    voided_by = db.Column(db.String(50))
    void_reason = db.Column(db.String(200))
    void_reference = db.Column(db.String(30))
''', 'voided_at = db.Column')
i = s.index('class ProductionRun(')
s, c = insert_after(s, r'^    override_reason = db\.Column\(db\.String\(200\)\)', '''    # Conversion cost: labour, power, pelleting, packaging. Absorbed into the finished feed's stock cost.
    conversion_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    conversion_cost_total = db.Column(db.Float, nullable=False, default=0.0)
    conversion_cost_source = db.Column(db.String(20))     # MANUAL, ITEM_DEFAULT or NONE
    output_cost_per_kg = db.Column(db.Float)              # full cost per kg of the finished feed from this batch
''', 'conversion_cost_per_kg = db.Column', start=i)
if 'class DailySummary' not in s:
    s = s.rstrip('\n') + '''


class DailySummary(db.Model):
    """One row per outlet per Nairobi day. A cache rebuilt by scripts/build_daily_summary.py."""
    __tablename__ = 'daily_summaries'
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.Date, nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    orders = db.Column(db.Integer, nullable=False, default=0)
    kg_sold = db.Column(db.Float, nullable=False, default=0.0)
    gross_sales = db.Column(db.Float, nullable=False, default=0.0)
    discounts = db.Column(db.Float, nullable=False, default=0.0)
    net_sales = db.Column(db.Float, nullable=False, default=0.0)
    cogs = db.Column(db.Float, nullable=False, default=0.0)
    gross_profit = db.Column(db.Float, nullable=False, default=0.0)
    credit_issued = db.Column(db.Float, nullable=False, default=0.0)
    refunds = db.Column(db.Float, nullable=False, default=0.0)
    voided_orders = db.Column(db.Integer, nullable=False, default=0)
    voided_value = db.Column(db.Float, nullable=False, default=0.0)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('day', 'location_id', name='uq_daily_summary_day_loc'),)
'''
    d = 'added'
else:
    d = 'already there'
save(p, s)
print('models.py: manual cost %s, void columns %s, production cost %s, DailySummary %s' % (a, b, c, d))

# ---------------- db.py
p = 'services/db.py'
s = load(p)
block = '''    additions.setdefault('order_headers', {}).update({'voided_at': 'DATETIME', 'voided_by': 'VARCHAR(50)',
                                                      'void_reason': 'VARCHAR(200)', 'void_reference': 'VARCHAR(30)'})
    additions.setdefault('production_runs', {}).update({'conversion_cost_per_kg': 'FLOAT NOT NULL DEFAULT 0',
                                                        'conversion_cost_total': 'FLOAT NOT NULL DEFAULT 0',
                                                        'conversion_cost_source': 'VARCHAR(20)', 'output_cost_per_kg': 'FLOAT'})
    additions.setdefault('feed_ingredients', {}).update({'manual_cost_per_kg': 'FLOAT', 'manual_cost_note': 'VARCHAR(200)',
                                                         'manual_cost_set_at': 'DATETIME'})
'''
if "'conversion_cost_total'" in s:
    e = 'already there'
else:
    m = re.search(r"^    if db\.engine\.dialect\.name != 'sqlite':\n        additions\['till_sessions'\]", s, re.M)
    if not m:
        raise SystemExit("ANCHOR NOT FOUND in services/db.py: the 'dialect.name != sqlite' block")
    s = s[:m.start()] + block + s[m.start():]
    e = 'added'
if "'5380'" in s:
    f = 'already there'
else:
    m = re.search(r"^(\s*)\('5370', '[^']*', 'EXPENSE'\),", s, re.M)
    if not m:
        raise SystemExit('ANCHOR NOT FOUND in services/db.py: account 5370 line')
    s = s[:m.end()] + "\n" + m.group(1) + "('5380', 'Production Cost Absorbed into Stock', 'EXPENSE')," + s[m.end():]
    f = 'added'
save(p, s)
print('db.py: column migrations %s, account 5380 %s' % (e, f))
