from services.db import db
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
class FeedIngredient(db.Model):
    __tablename__ = 'feed_ingredients'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    category = db.Column(db.String(50))

    # --- UOM CONVERSION COLUMNS ---
    purchase_uom = db.Column(db.String(20), default='KG')
    stock_uom = db.Column(db.String(20), default='KG')
    conversion_type = db.Column(db.String(20), default='FIXED')
    conversion_factor = db.Column(db.Float, default=1.0)

    cost_per_kg = db.Column(db.Float, default=0.0)
    replacement_cost_per_kg = db.Column(db.Float, default=0.0)   # what it costs to BUY today; the Lab optimises on this when set
    stock_quantity_kg = db.Column(db.Float, default=0.0)
    reserved_quantity_kg = db.Column(db.Float, default=0.0)
    bag_size_kg = db.Column(db.Float, default=70.0)
    retail_price_per_kg = db.Column(db.Float, default=0.0)
    crude_protein_pct = db.Column(db.Float, default=0.0)
    metabolizable_energy_mcal = db.Column(db.Float, default=0.0)
    crude_fiber_pct = db.Column(db.Float, nullable=False, default=0.0)
    calcium_pct = db.Column(db.Float, nullable=False, default=0.0)
    phosphorus_pct = db.Column(db.Float, nullable=False, default=0.0)   # available phosphorus
    lysine_pct = db.Column(db.Float, nullable=False, default=0.0)
    methionine_pct = db.Column(db.Float, nullable=False, default=0.0)
    # Safe upper limit for this ingredient in a ration, as % of the mix (100 = no limit).
    max_inclusion_pct = db.Column(db.Float, nullable=False, default=100.0)
    # False = hidden from Stock and POS only. Formulation, purchasing and rations still use the item.
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    # Manual cost per kg set by an admin. Raw material: replacement cost for formula costing and repricing alerts
    # (never changes stock valuation or the ledger). Finished feed: default conversion cost per kg at production.
    manual_cost_per_kg = db.Column(db.Float)
    manual_cost_note = db.Column(db.String(200))
    manual_cost_set_at = db.Column(db.DateTime)
    # Admin-starred "favourite" items. The customer price list PDF contains ONLY these.
    is_favourite = db.Column(db.Boolean, nullable=False, default=False)

class Customer(db.Model):
    __tablename__ = 'customers'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(20))
    location = db.Column(db.String(100))
    customer_type = db.Column(db.String(20), default='RETAIL')
    current_balance = db.Column(db.Float, default=0.0)
    credit_limit = db.Column(db.Float, default=0.0)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))

class CustomerPayment(db.Model):
    __tablename__ = 'customer_payments'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class CustomerDebtEntry(db.Model):
    """Debt added to a customer without a sale (old balances from before the system)."""
    __tablename__ = 'customer_debt_entries'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    customer_id = db.Column(db.Integer, db.ForeignKey('customers.id'), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    note = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class Location(db.Model):
    __tablename__ = 'locations'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100))
    code = db.Column(db.String(20))
    phone = db.Column(db.String(30))                       # printed on receipts
    receipt_width = db.Column(db.Integer, default=80)      # paper width in mm: 80 or 58
    location_type = db.Column(db.String(20))

class LocationStock(db.Model):
    __tablename__ = 'location_stocks'
    id = db.Column(db.Integer, primary_key=True)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    quantity_kg = db.Column(db.Float, nullable=False, default=0.0)
    reserved_quantity_kg = db.Column(db.Float, nullable=False, default=0.0)
    unit_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    __table_args__ = (db.UniqueConstraint('location_id', 'ingredient_id', name='uq_location_stock_item'),)

class Supplier(db.Model):
    __tablename__ = 'suppliers'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    contact_info = db.Column(db.String(255)) # Legacy field
    
    # --- NEW SUPPLIER FIELDS ---
    phone = db.Column(db.String(50))
    location = db.Column(db.String(100))
    items_dealing = db.Column(db.String(255))
    description = db.Column(db.Text)
    
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
class Account(db.Model):
    __tablename__ = 'accounts'
    id = db.Column(db.Integer, primary_key=True)
    account_code = db.Column(db.String(20))
    name = db.Column(db.String(100))
    category = db.Column(db.String(50))

class AnimalRequirement(db.Model):
    __tablename__ = 'animal_requirements'
    id = db.Column(db.Integer, primary_key=True)
    species_stage = db.Column(db.String(100))
    min_cp = db.Column(db.Float, default=0.0)
    min_me = db.Column(db.Float, default=0.0)
    max_fiber = db.Column(db.Float, nullable=False, default=0.0)  # max crude fibre %, 0 = not enforced
    min_calcium = db.Column(db.Float, nullable=False, default=0.0)    # all below: 0 = not enforced
    max_calcium = db.Column(db.Float, nullable=False, default=0.0)
    min_phosphorus = db.Column(db.Float, nullable=False, default=0.0)
    min_lysine = db.Column(db.Float, nullable=False, default=0.0)
    min_methionine = db.Column(db.Float, nullable=False, default=0.0)

class TillSession(db.Model):
    __tablename__ = 'till_sessions'
    __table_args__ = (db.Index('uq_till_open_key', 'open_key', unique=True),)
    id = db.Column(db.Integer, primary_key=True)
    cashier_name = db.Column(db.String(50))
    opening_cash = db.Column(db.Float, default=0.0)
    expected_cash = db.Column(db.Float, default=0.0)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    opened_at = db.Column(db.DateTime, default=datetime.utcnow)
    closed_at = db.Column(db.DateTime)
    status = db.Column(db.String(20), nullable=False, default='OPEN')
    counted_cash = db.Column(db.Float)
    cash_variance = db.Column(db.Float)
    open_key = db.Column(db.String(120))

class OrderHeader(db.Model):
    __tablename__ = 'order_headers'
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.String(50))
    customer_id = db.Column(db.Integer)
    total_amount = db.Column(db.Float, default=0.0)
    discount_amount = db.Column(db.Float, default=0.0)
    paid_amount = db.Column(db.Float, default=0.0)
    change_due = db.Column(db.Float, default=0.0)
    credit_amount = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='COMPLETED')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    receipt_seq = db.Column(db.Integer)                    # 1, 2, 3 ... per outlet, no gaps
    receipt_no = db.Column(db.String(30))                  # e.g. EMN-000123
    discount_reason = db.Column(db.String(20))
    discount_approver = db.Column(db.String(100))
    balance_after = db.Column(db.Float)                    # customer's balance owed straight after this sale
    offline_sold_at = db.Column(db.DateTime)               # when the cashier rang it up on a disconnected phone (UTC); books still post at sync time
    voided_at = db.Column(db.DateTime)                     # set when a wrong sale is cancelled (status becomes VOIDED)
    voided_by = db.Column(db.String(50))
    void_reason = db.Column(db.String(200))
    void_reference = db.Column(db.String(30))

class OrderLine(db.Model):
    __tablename__ = 'order_lines'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer)
    ingredient_id = db.Column(db.Integer)
    unit_type = db.Column(db.String(20))
    qty_entered = db.Column(db.Float, default=0.0)
    subtotal = db.Column(db.Float, default=0.0)
    unit_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    qty_kg = db.Column(db.Float)                           # total kg on this line (qty x pack size)

class PaymentSplit(db.Model):
    __tablename__ = 'payment_splits'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer)
    payment_method = db.Column(db.String(50))
    amount = db.Column(db.Float, default=0.0)
    reference = db.Column(db.String(100))
    # M-Pesa / bank charge deducted from this payment before it reaches the account.
    channel_fee = db.Column(db.Float, nullable=False, default=0.0)

class IdempotencyKey(db.Model):
    __tablename__ = 'idempotency_keys'
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True)
    response_json = db.Column(db.JSON)
    request_hash = db.Column(db.String(64))
    created_by = db.Column(db.String(50))
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class StockMovement(db.Model):
    __tablename__ = 'stock_movements'
    id = db.Column(db.Integer, primary_key=True)
    ingredient_id = db.Column(db.Integer)
    movement_type = db.Column(db.String(50))
    qty_kg = db.Column(db.Float, default=0.0)
    reference_id = db.Column(db.String(100))
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    reason = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=True)

class InventoryTransfer(db.Model):
    __tablename__ = 'inventory_transfers'
    id = db.Column(db.Integer, primary_key=True)
    transfer_no = db.Column(db.String(50), unique=True, nullable=False)
    from_location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    to_location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    quantity_kg = db.Column(db.Float, nullable=False)
    unit_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    received_quantity_kg = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(30), nullable=False, default='IN_TRANSIT')
    reason = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    received_by = db.Column(db.String(50))
    completed_at = db.Column(db.DateTime)
    shortfall_quantity_kg = db.Column(db.Float, nullable=False, default=0.0)
    shortfall_reason = db.Column(db.String(200))
    closed_by = db.Column(db.String(50))

class InventoryTransferReceipt(db.Model):
    __tablename__ = 'inventory_transfer_receipts'
    id = db.Column(db.Integer, primary_key=True)
    transfer_id = db.Column(db.Integer, db.ForeignKey('inventory_transfers.id'), nullable=False)
    quantity_kg = db.Column(db.Float, nullable=False)
    received_by = db.Column(db.String(50), nullable=False)
    received_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    note = db.Column(db.String(200))

class OperatingExpense(db.Model):
    __tablename__ = 'operating_expenses'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    category = db.Column(db.String(30), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False)
    description = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class OwnerWithdrawal(db.Model):
    __tablename__ = 'owner_withdrawals'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    reason = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class EquipmentPurchase(db.Model):
    __tablename__ = 'equipment_purchases'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    description = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class CashWalkOpening(db.Model):
    __tablename__ = 'cash_walk_openings'
    id = db.Column(db.Integer, primary_key=True)
    as_of_date = db.Column(db.Date, unique=True, nullable=False)
    cash = db.Column(db.Float, nullable=False, default=0.0)
    inventory = db.Column(db.Float, nullable=False, default=0.0)
    debtors = db.Column(db.Float, nullable=False, default=0.0)
    creditors = db.Column(db.Float, nullable=False, default=0.0)
    equipment = db.Column(db.Float, nullable=False, default=0.0)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class TillCashMovement(db.Model):
    __tablename__ = 'till_cash_movements'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'), nullable=False)
    movement_type = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Float, nullable=False)
    reason = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class SalesRefund(db.Model):
    __tablename__ = 'sales_refunds'
    id = db.Column(db.Integer, primary_key=True)
    reference = db.Column(db.String(50), unique=True, nullable=False)
    order_id = db.Column(db.Integer, db.ForeignKey('order_headers.id'), nullable=False)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'), nullable=False)
    till_session_id = db.Column(db.Integer, db.ForeignKey('till_sessions.id'))
    amount = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(20), nullable=False)
    reason = db.Column(db.String(200), nullable=False)
    created_by = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class SalesRefundLine(db.Model):
    __tablename__ = 'sales_refund_lines'
    id = db.Column(db.Integer, primary_key=True)
    refund_id = db.Column(db.Integer, db.ForeignKey('sales_refunds.id'), nullable=False)
    order_line_id = db.Column(db.Integer, db.ForeignKey('order_lines.id'), nullable=False)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    quantity_kg = db.Column(db.Float, nullable=False)
    unit_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)

class LedgerEntry(db.Model):
    __tablename__ = 'ledger_entries'
    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.String(50))
    amount = db.Column(db.Float, default=0.0)
    idempotency_key = db.Column(db.String(100))
    description = db.Column(db.String(255))
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

class ProductionBatch(db.Model):
    __tablename__ = 'production_batches'
    id = db.Column(db.Integer, primary_key=True)
    batch_no = db.Column(db.String(50))
    formula_name = db.Column(db.String(100))
    target_output_ingredient_id = db.Column(db.Integer)
    planned_output_kg = db.Column(db.Float, default=0.0)
    actual_output_kg = db.Column(db.Float, default=0.0)

class MillingRun(db.Model):
    __tablename__ = 'milling_runs'
    id = db.Column(db.Integer, primary_key=True)
    run_no = db.Column(db.String(50), unique=True)
    customer_name = db.Column(db.String(100), nullable=False, default='Walk-in customer')
    customer_phone = db.Column(db.String(20))
    grain_description = db.Column(db.String(100), nullable=False, default='Maize')
    input_qty_kg = db.Column(db.Float, nullable=False, default=0.0)
    output_qty_kg = db.Column(db.Float, nullable=False, default=0.0)
    variance_loss_kg = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.String(200))
    service_sale_reference = db.Column(db.String(50))
    created_by = db.Column(db.String(50))
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class InternalMillingRun(db.Model):
    """Company-owned grain milled in-house (e.g. whole maize -> broken maize).
    All input cost plus electricity is carried into the output, so losses raise the cost per kg."""
    __tablename__ = 'internal_milling_runs'
    id = db.Column(db.Integer, primary_key=True)
    run_no = db.Column(db.String(50), unique=True, nullable=False)
    input_ingredient_id = db.Column(db.Integer, nullable=False)
    output_ingredient_id = db.Column(db.Integer, nullable=False)
    input_kg = db.Column(db.Float, nullable=False)
    output_kg = db.Column(db.Float, nullable=False)
    loss_kg = db.Column(db.Float, nullable=False, default=0.0)
    loss_pct = db.Column(db.Float, nullable=False, default=0.0)
    input_cost = db.Column(db.Float, nullable=False, default=0.0)
    electricity_rate_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    electricity_cost = db.Column(db.Float, nullable=False, default=0.0)
    output_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.String(200))
    created_by = db.Column(db.String(50))
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class CustomerMergeLog(db.Model):
    """Audit row written whenever one customer record is merged into another."""
    __tablename__ = 'customer_merge_log'
    id = db.Column(db.Integer, primary_key=True)
    source_id = db.Column(db.Integer, nullable=False)
    source_name = db.Column(db.String(100))
    target_id = db.Column(db.Integer, nullable=False)
    target_name = db.Column(db.String(100))
    orders_moved = db.Column(db.Integer, default=0)
    payments_moved = db.Column(db.Integer, default=0)
    debt_entries_moved = db.Column(db.Integer, default=0)
    balance_moved = db.Column(db.Float, default=0.0)
    merged_by = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

class ProductionRun(db.Model):
    __tablename__ = 'production_runs'
    id = db.Column(db.Integer, primary_key=True)
    batch_no = db.Column(db.String(50), unique=True, nullable=False)
    formula_name = db.Column(db.String(100), nullable=False)
    output_ingredient_id = db.Column(db.Integer, nullable=False)
    planned_output_kg = db.Column(db.Float, nullable=False)
    actual_output_kg = db.Column(db.Float, nullable=False)
    total_input_kg = db.Column(db.Float, nullable=False)
    loss_kg = db.Column(db.Float, nullable=False, default=0.0)
    loss_pct = db.Column(db.Float, nullable=False, default=0.0)
    loss_reason = db.Column(db.String(200))
    total_input_cost = db.Column(db.Float, nullable=False, default=0.0)
    loss_cost = db.Column(db.Float, nullable=False, default=0.0)
    created_by = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    formula_id = db.Column(db.Integer, db.ForeignKey('saved_formulas.id'))
    # Release-gate audit: PASS, OVERRIDDEN (admin released a blocked formula) or GRACE (grace mode). NULL on older runs.
    gate_status = db.Column(db.String(20))
    gate_reasons = db.Column(db.Text)            # why the check failed at the moment of release
    override_by = db.Column(db.String(50))
    override_reason = db.Column(db.String(200))
    # Conversion cost: labour, power, pelleting, packaging. Absorbed into the finished feed's stock cost.
    conversion_cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    conversion_cost_total = db.Column(db.Float, nullable=False, default=0.0)
    conversion_cost_source = db.Column(db.String(20))     # MANUAL, ITEM_DEFAULT or NONE
    output_cost_per_kg = db.Column(db.Float)              # full cost per kg of the finished feed from this batch

class ProductionRunLine(db.Model):
    __tablename__ = 'production_run_lines'
    id = db.Column(db.Integer, primary_key=True)
    production_run_id = db.Column(db.Integer, nullable=False)
    ingredient_id = db.Column(db.Integer, nullable=False)
    planned_qty_kg = db.Column(db.Float, nullable=False, default=0.0)
    actual_qty_kg = db.Column(db.Float, nullable=False)
    cost_per_kg = db.Column(db.Float, nullable=False, default=0.0)
    line_cost = db.Column(db.Float, nullable=False, default=0.0)
    
class PurchaseOrderHeader(db.Model):
    __tablename__ = 'purchase_order_headers'
    id = db.Column(db.Integer, primary_key=True)
    po_number = db.Column(db.String(50), unique=True, nullable=False)
    supplier_id = db.Column(db.Integer, nullable=False)
    location_id = db.Column(db.String(50), default='Main Store')
    order_date = db.Column(db.DateTime, default=datetime.utcnow)
    expected_date = db.Column(db.DateTime)
    payment_terms = db.Column(db.String(50)) # e.g., '30 Days'
    total_amount = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(20), default='DRAFT') # DRAFT, APPROVED, PARTIALLY_RECEIVED, FULLY_RECEIVED, CANCELLED

class PurchaseOrderLine(db.Model):
    __tablename__ = 'purchase_order_lines'
    id = db.Column(db.Integer, primary_key=True)
    po_header_id = db.Column(db.Integer, nullable=False)
    ingredient_id = db.Column(db.Integer, nullable=False)
    qty_ordered = db.Column(db.Float, default=0.0)
    unit_cost = db.Column(db.Float, default=0.0)
    subtotal = db.Column(db.Float, default=0.0)
    # Snapshot of the item's purchase rule when the PO was written. qty_ordered and unit_cost are in
    # purchase_uom (BAG/KG/TON); one UOM unit = conversion_factor kg when conversion_type is FIXED.
    # Later edits to the item master never change what an open PO means.
    purchase_uom = db.Column(db.String(20))
    conversion_type = db.Column(db.String(20))
    conversion_factor = db.Column(db.Float)

    # --- NEW: GRN TRACKING COLUMNS ---
    qty_received = db.Column(db.Float, default=0.0)
    qty_rejected = db.Column(db.Float, default=0.0)

class GoodsReceiptNote(db.Model):
    __tablename__ = 'goods_receipt_notes'
    id = db.Column(db.Integer, primary_key=True)
    grn_number = db.Column(db.String(50), unique=True, nullable=False)
    po_header_id = db.Column(db.Integer, nullable=False)
    supplier_id = db.Column(db.Integer, nullable=False)
    received_date = db.Column(db.DateTime, default=datetime.utcnow)
    delivery_note = db.Column(db.String(100))
    vehicle_reg = db.Column(db.String(20))
    status = db.Column(db.String(20), default='POSTED')
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    # Transport is its own cost with its own payee. It is never added to the supplier's goods invoice.
    goods_value = db.Column(db.Float, default=0.0)
    transport_amount = db.Column(db.Float, default=0.0)
    transport_payee = db.Column(db.String(100))
    transport_method = db.Column(db.String(20))          # CASH / MPESA / BANK / ON_ACCOUNT
    transport_supplier_id = db.Column(db.Integer)        # transporter's payable account when ON_ACCOUNT
    transport_allocation = db.Column(db.String(10))      # WEIGHT or VALUE
    transport_reference = db.Column(db.String(100))

class GoodsReceiptLine(db.Model):
    __tablename__ = 'goods_receipt_lines'
    id = db.Column(db.Integer, primary_key=True)
    grn_id = db.Column(db.Integer, nullable=False)
    po_line_id = db.Column(db.Integer, nullable=False)
    ingredient_id = db.Column(db.Integer, nullable=False)
    qty_received = db.Column(db.Float, default=0.0)
    qty_accepted = db.Column(db.Float, default=0.0)
    qty_rejected = db.Column(db.Float, default=0.0)
    qty_rejected_po_uom = db.Column(db.Float, default=0.0)
    batch_number = db.Column(db.String(50))
    expiry_date = db.Column(db.DateTime)
    unit_cost = db.Column(db.Float, default=0.0) # Captured at time of receipt (price per PO UOM)
    landed_cost_per_kg = db.Column(db.Float)     # (goods value + allocated transport) / accepted kg
    transport_allocated = db.Column(db.Float, default=0.0)
    
class GeneralLedgerEntry(db.Model):
    __tablename__ = 'general_ledger_entries'
    id = db.Column(db.Integer, primary_key=True)
    transaction_ref = db.Column(db.String(50), nullable=False)  # Fixed column name
    account_code = db.Column(db.String(20), nullable=False)
    debit = db.Column(db.Float, default=0.0)
    credit = db.Column(db.Float, default=0.0)
    source_type = db.Column(db.String(50))
    source_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
class User(db.Model):
    __tablename__ = 'app_users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    full_name = db.Column(db.String(100))
    role = db.Column(db.String(20), nullable=False)       # admin / accountant / sales / warehouse / factory / investor (read-only)
    location = db.Column(db.String(30), nullable=False)   # factory / branch1
    location_id = db.Column(db.Integer, db.ForeignKey('locations.id'))
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    failed_attempts = db.Column(db.Integer, default=0)
    locked_until = db.Column(db.DateTime)

    def set_password(self, pw):
        if self.role == 'investor':
            # a read-only outside user signs in over the internet: a real password, not a till PIN
            if len(pw) < 10 or pw.isdigit():
                raise ValueError('An investor password needs at least 10 characters and cannot be only digits.')
        elif not pw.isdigit() or len(pw) != 4:
            raise ValueError('User PINs must be exactly four numeric digits.')
        self.password_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.password_hash, pw)


class SupplierTxn(db.Model):
    __tablename__ = 'supplier_txns'
    id = db.Column(db.Integer, primary_key=True)
    supplier_id = db.Column(db.Integer, nullable=False)
    po_id = db.Column(db.Integer)
    ref = db.Column(db.String(50))
    kind = db.Column(db.String(20), nullable=False)   # PURCHASE (owed) or PAYMENT
    amount = db.Column(db.Float, nullable=False)
    method = db.Column(db.String(20))
    note = db.Column(db.String(200))
    created_by = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ItemPrice(db.Model):
    __tablename__ = 'item_prices'
    id = db.Column(db.Integer, primary_key=True)
    ingredient_id = db.Column(db.Integer, nullable=False)
    pack_kg = db.Column(db.Float, nullable=False)   # 50, 70 ... (1 kg uses retail_price_per_kg)
    price = db.Column(db.Float, nullable=False)     # price of ONE pack


class SavedFormula(db.Model):
    __tablename__ = 'saved_formulas'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    notes = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Set when a formula is saved from the Formulation Lab against a requirement profile. Such a formula
    # is re-verified live before it can be used in production (see services/formulation_engine.py).
    profile_id = db.Column(db.Integer, db.ForeignKey('requirement_profiles.id'), nullable=True)
    last_verified_ok = db.Column(db.Boolean, nullable=True)
    last_verified_at = db.Column(db.DateTime, nullable=True)
    # Archived formulas are hidden from production pickers and the Lab, but kept for history; never deleted.
    is_archived = db.Column(db.Boolean, nullable=False, default=False)
    archived_at = db.Column(db.DateTime, nullable=True)
    lines = db.relationship('SavedFormulaLine', backref='formula', cascade='all, delete-orphan')


class SavedFormulaLine(db.Model):
    __tablename__ = 'saved_formula_lines'
    id = db.Column(db.Integer, primary_key=True)
    formula_id = db.Column(db.Integer, db.ForeignKey('saved_formulas.id'), nullable=False)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    pct = db.Column(db.Float, nullable=False)
    # Optional hand-typed cost per kg for THIS formula only (what-if pricing). NULL = use the live ingredient cost.
    # Never used for stock valuation, GRNs or the ledger.
    manual_cost = db.Column(db.Float, nullable=True)


class FormulaAlias(db.Model):
    __tablename__ = 'formula_aliases'
    id = db.Column(db.Integer, primary_key=True)
    alias = db.Column(db.String(150), nullable=False, unique=True)
    ingredient_id = db.Column(db.Integer, nullable=False)


class Nutrient(db.Model):
    """One column in the ingredient nutrient matrix. basis says how ingredient values are written:
    asfed = as fed, dm = per kg dry matter, pct_cp = percent of that ingredient's crude protein."""
    __tablename__ = 'nutrients'
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(20), nullable=False, unique=True)
    name = db.Column(db.String(100), nullable=False)
    unit = db.Column(db.String(20), nullable=False, default='%')
    basis = db.Column(db.String(10), nullable=False, default='asfed')
    group = db.Column(db.String(30), nullable=False, default='other')
    line_per = db.Column(db.String(20), nullable=False, default='asfed')   # default denominator for a requirement line
    line_scale = db.Column(db.Float, nullable=False, default=1.0)
    aliases = db.Column(db.String(400), nullable=False, default='')        # '|' separated, normalised
    sort = db.Column(db.Integer, nullable=False, default=0)


class IngredientNutrient(db.Model):
    """A nutrient value for one ingredient. A missing row means UNKNOWN, never zero."""
    __tablename__ = 'ingredient_nutrients'
    id = db.Column(db.Integer, primary_key=True)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    nutrient_code = db.Column(db.String(20), nullable=False)
    value = db.Column(db.Float, nullable=False)
    source = db.Column(db.String(200))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow)
    source_type = db.Column(db.String(20), nullable=False, default='legacy')
    confirmed = db.Column(db.Boolean, nullable=False, default=False)
    __table_args__ = (db.UniqueConstraint('ingredient_id', 'nutrient_code', name='uq_ingredient_nutrient'),)


class RequirementProfile(db.Model):
    __tablename__ = 'requirement_profiles'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    species = db.Column(db.String(30), nullable=False, default='other')
    stage = db.Column(db.String(60))
    source = db.Column(db.String(300))           # where these requirements came from
    notes = db.Column(db.String(300))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    lines = db.relationship('RequirementLine', backref='profile', cascade='all, delete-orphan',
                            order_by='RequirementLine.sort')
    ingredient_bounds = db.relationship('ProfileIngredientBound', backref='profile', cascade='all, delete-orphan')


class ProfileIngredientBound(db.Model):
    __tablename__ = 'profile_ingredient_bounds'
    id = db.Column(db.Integer, primary_key=True)
    profile_id = db.Column(db.Integer, db.ForeignKey('requirement_profiles.id'), nullable=False)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    min_pct = db.Column(db.Float, nullable=False, default=0.0)
    max_pct = db.Column(db.Float, nullable=False, default=100.0)
    source = db.Column(db.String(300), nullable=False)
    __table_args__ = (db.UniqueConstraint('profile_id', 'ingredient_id', name='uq_profile_ingredient_bound'),)


class IngredientNutrientHistory(db.Model):
    __tablename__ = 'ingredient_nutrient_history'
    id = db.Column(db.Integer, primary_key=True)
    ingredient_id = db.Column(db.Integer, db.ForeignKey('feed_ingredients.id'), nullable=False)
    nutrient_code = db.Column(db.String(20), nullable=False)
    value = db.Column(db.Float, nullable=False)
    source = db.Column(db.String(200))
    source_type = db.Column(db.String(20), nullable=False)
    confirmed = db.Column(db.Boolean, nullable=False, default=False)
    recorded_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class RequirementPreset(db.Model):
    __tablename__ = 'requirement_presets'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False, unique=True)
    genotype = db.Column(db.String(100), nullable=False)
    stage = db.Column(db.String(100), nullable=False)
    age_min_days = db.Column(db.Integer)
    age_max_days = db.Column(db.Integer)
    sid_lys_g_mcal = db.Column(db.Float)
    ideal_aa_json = db.Column(db.Text, nullable=False, default='{}')
    me_min_mcal = db.Column(db.Float)
    me_max_mcal = db.Column(db.Float)
    source = db.Column(db.String(300), nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class RequirementLine(db.Model):
    __tablename__ = 'requirement_lines'
    id = db.Column(db.Integer, primary_key=True)
    profile_id = db.Column(db.Integer, db.ForeignKey('requirement_profiles.id'), nullable=False)
    nutrient_code = db.Column(db.String(20), nullable=False)
    per = db.Column(db.String(20), nullable=False, default='asfed')   # asfed | dm | another nutrient code (ratio)
    scale = db.Column(db.Float, nullable=False, default=1.0)         # 100 for "% of CP" style lines
    min_value = db.Column(db.Float)
    max_value = db.Column(db.Float)
    tolerance = db.Column(db.Float, nullable=False, default=0.0)
    required = db.Column(db.Boolean, nullable=False, default=True)   # False = advisory only
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    sort = db.Column(db.Integer, nullable=False, default=0)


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
