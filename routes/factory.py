from services.idempotency import idempotent
import math
import uuid
from datetime import datetime

from flask import Blueprint, current_app, g, jsonify, request
from services.errors import error_response

from routes.auth import roles_required
from services.db import db
from services.models import (
    FeedIngredient,
    MillingRun,
    ProductionRun,
    ProductionRunLine,
    StockMovement,
)
from services.inventory import resolve_location, location_stock, change_stock, receive_stock

MAX_CONVERSION_COST_PER_KG = 200.0   # KSh per kg of finished feed; anything above is almost certainly a typo
factory_bp = Blueprint('factory', __name__)


@factory_bp.route('/api/formulate', methods=['POST'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def run_formulation():
    return jsonify(status='error', message='The legacy calculator is retired. Create and release a formula in the Formulation Lab.'), 410


@factory_bp.route('/api/formulate/requirements', methods=['GET'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def get_stage_requirements():
    return jsonify(status='error', message='Legacy animal targets are retired. Use saved requirement profiles in the Formulation Lab.'), 410


@factory_bp.route('/api/formulate/requirements', methods=['POST'])
@roles_required('admin', 'accountant')
def save_stage_requirements():
    return jsonify(status='error', message='Legacy animal targets are retired. Use saved requirement profiles in the Formulation Lab.'), 410


@factory_bp.route('/api/factory/milling-runs', methods=['GET', 'POST'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
@idempotent('milling-run')
def milling_runs():
    try:
        location = resolve_location((request.get_json(silent=True) or {}).get('location_id')
                                    if request.method == 'POST' else request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)

    if request.method == 'GET':
        runs = (MillingRun.query.filter_by(location_id=location.id)
                .order_by(MillingRun.created_at.desc()).limit(100).all())
        return jsonify([{
            'run_no': run.run_no,
            'customer_name': run.customer_name,
            'customer_phone': run.customer_phone or '',
            'grain_description': run.grain_description,
            'input_qty_kg': round(run.input_qty_kg, 2),
            'output_qty_kg': round(run.output_qty_kg, 2),
            'loss_kg': round(run.variance_loss_kg, 2),
            'notes': run.notes or '',
            'service_sale_reference': run.service_sale_reference or '',
            'created_by': run.created_by or '',
            'created_at': run.created_at.strftime('%Y-%m-%d %H:%M') if run.created_at else '',
        } for run in runs])

    data = request.get_json(silent=True) or {}
    customer = str(data.get('customer_name') or 'Walk-in customer').strip()
    grain = str(data.get('grain_description') or 'Maize').strip()
    phone = str(data.get('customer_phone') or '').strip()
    notes = str(data.get('notes') or '').strip()
    sale_ref = str(data.get('service_sale_reference') or '').strip()
    if not customer or len(customer) > 100 or not grain or len(grain) > 100:
        return jsonify(status='error', message='Enter valid customer and grain details.'), 400
    if any(len(value) > limit for value, limit in ((phone, 20), (notes, 200), (sale_ref, 50))):
        return jsonify(status='error', message='Phone, notes, or sale reference is too long.'), 400
    try:
        input_kg = _positive_number(data.get('input_qty_kg'), 'Grain weight received')
        output_kg = _positive_number(data.get('output_qty_kg'), 'Milled weight returned', allow_zero=True)
        if output_kg > input_kg + 0.001:
            raise ValueError('Returned weight cannot exceed the grain received.')
        run = MillingRun(
            run_no=f'MILL-{uuid.uuid4().hex[:10].upper()}',
            customer_name=customer, customer_phone=phone or None,
            grain_description=grain, input_qty_kg=input_kg,
            output_qty_kg=output_kg, variance_loss_kg=round(input_kg - output_kg, 3),
            notes=notes or None, service_sale_reference=sale_ref or None,
            created_by=g.user.username, location_id=location.id,
            created_at=datetime.utcnow(),
        )
        db.session.add(run)
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        return error_response(exc)
    except Exception:
        db.session.rollback()
        return jsonify(status='error', message='Could not record the customer milling job.'), 500
    return jsonify(status='success', run_no=run.run_no, loss_kg=run.variance_loss_kg), 201


ELECTRICITY_RATE_PER_KG = 2.0   # KES per kg of grain milled, added to the cost of the milled product


@factory_bp.route('/api/factory/own-milling', methods=['GET', 'POST'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
@idempotent('own-milling-run')
def own_milling_runs():
    """Mill company-owned grain into another stock item.

    cost of output = (input kg x stock cost) + (input kg x electricity rate)
    Loss is the weight difference; its cost stays inside the output, so a loss raises the cost per kg.
    """
    from services.models import InternalMillingRun
    from services.ledger_service import post_gl_transaction
    try:
        location = resolve_location((request.get_json(silent=True) or {}).get('location_id')
                                    if request.method == 'POST' else request.args.get('location_id'))
    except ValueError as exc:
        return jsonify(status='error', message=str(exc)), 400

    if request.method == 'GET':
        runs = (InternalMillingRun.query.filter_by(location_id=location.id)
                .order_by(InternalMillingRun.created_at.desc()).limit(100).all())
        names = {i.id: i.name for i in FeedIngredient.query.filter(FeedIngredient.id.in_(
            {r.input_ingredient_id for r in runs} | {r.output_ingredient_id for r in runs})).all()} if runs else {}
        return jsonify([{
            'run_no': r.run_no, 'input_name': names.get(r.input_ingredient_id, '?'),
            'output_name': names.get(r.output_ingredient_id, '?'),
            'input_kg': round(r.input_kg, 2), 'output_kg': round(r.output_kg, 2),
            'loss_kg': round(r.loss_kg, 2), 'loss_pct': round(r.loss_pct, 2),
            'input_cost': round(r.input_cost, 2), 'electricity_cost': round(r.electricity_cost, 2),
            'output_cost_per_kg': round(r.output_cost_per_kg, 2), 'notes': r.notes or '',
            'created_by': r.created_by or '', 'created_at': r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else '',
        } for r in runs])

    data = request.get_json(silent=True) or {}
    notes = str(data.get('notes') or '').strip()
    try:
        if len(notes) > 200:
            raise ValueError('Notes must be 200 characters or fewer.')
        in_id, out_id = int(data.get('input_ingredient_id')), int(data.get('output_ingredient_id'))
        if in_id == out_id:
            raise ValueError('Choose a different item for the milled output.')
        input_kg = _positive_number(data.get('input_kg'), 'Grain milled')
        output_kg = _positive_number(data.get('output_kg'), 'Milled weight obtained')
        rate = _positive_number(data.get('electricity_rate_per_kg', ELECTRICITY_RATE_PER_KG),
                                'Electricity rate', allow_zero=True)
        if rate > 50:
            raise ValueError('Electricity rate per kg looks too high (maximum 50).')
        if output_kg > input_kg + 0.001:
            raise ValueError('Milled weight cannot exceed the grain put in.')
        items = {i.id: i for i in FeedIngredient.query.filter(FeedIngredient.id.in_([in_id, out_id]))
                 .order_by(FeedIngredient.id).with_for_update().all()}
        if len(items) != 2:
            raise ValueError('Input or output item not found.')
        src, dst = items[in_id], items[out_id]
        for item in (src, dst):
            if not (item.category or '').startswith('Raw'):
                raise ValueError(f'{item.name} is not a raw material item.')
        src_stock = location_stock(location.id, src.id, lock=True)
        if input_kg > (src_stock.quantity_kg or 0.0) + 0.000001:
            raise ValueError(f'Insufficient stock for {src.name}. Available: {(src_stock.quantity_kg or 0.0):.2f} kg.')
        unit_cost = src_stock.unit_cost_per_kg or 0.0
        if unit_cost <= 0:
            raise ValueError(f'{src.name} has no cost on record at this outlet. Receive it with a cost first.')

        input_cost = round(input_kg * unit_cost, 2)
        electricity = round(input_kg * rate, 2)
        total_cost = round(input_cost + electricity, 2)
        loss_kg = round(max(0.0, input_kg - output_kg), 3)
        loss_pct = (loss_kg / input_kg * 100.0) if input_kg else 0.0
        run_no = f'OMILL-{uuid.uuid4().hex[:10].upper()}'
        run = InternalMillingRun(
            run_no=run_no, input_ingredient_id=src.id, output_ingredient_id=dst.id,
            input_kg=input_kg, output_kg=output_kg, loss_kg=loss_kg, loss_pct=loss_pct,
            input_cost=input_cost, electricity_rate_per_kg=rate, electricity_cost=electricity,
            output_cost_per_kg=total_cost / output_kg, notes=notes or None,
            created_by=g.user.username, location_id=location.id, created_at=datetime.utcnow())
        db.session.add(run)
        db.session.flush()
        change_stock(location.id, src, -input_kg, 'MILLING_CONSUMPTION', run_no)
        receive_stock(location.id, dst, output_kg, total_cost / output_kg, 'MILLING_OUTPUT', run_no)
        # Balanced: Dr inventory (output) = Cr inventory (grain used) + Cr 5370 (electricity absorbed into stock).
        # The full electricity bill stays in Utilities (5310) with lights, incubators etc; 5370 is the milling share.
        legs = [('1200', total_cost, 0.0), ('1200', 0.0, input_cost)]
        if electricity > 0:
            legs.append(('5370', 0.0, electricity))
        post_gl_transaction(run_no, legs, 'OWN_MILLING', run.id)
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        return jsonify(status='error', message=str(exc)), 400
    except Exception:
        db.session.rollback()
        return jsonify(status='error', message='Could not record the milling run.'), 500
    return jsonify(status='success', run_no=run_no, input_kg=round(input_kg, 2), output_kg=round(output_kg, 2),
                   loss_kg=round(loss_kg, 2), loss_pct=round(loss_pct, 2), input_cost=input_cost,
                   electricity_cost=electricity, total_cost=total_cost,
                   output_cost_per_kg=round(total_cost / output_kg, 2)), 201


def _positive_number(value, label, allow_zero=False):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{label} must be a number.')
    if not math.isfinite(number) or (number < 0 if allow_zero else number <= 0):
        qualifier = 'zero or more' if allow_zero else 'above zero'
        raise ValueError(f'{label} must be {qualifier}.')
    return number


@factory_bp.route('/api/factory/produce', methods=['POST'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
@idempotent('production-run')
def record_production_run():
    data = request.get_json(silent=True) or {}
    formula_name = str(data.get('formula_name') or '').strip()
    loss_reason = str(data.get('loss_reason') or '').strip()
    if not formula_name or len(formula_name) > 100:
        return jsonify(status='error', message='Enter a formula name (up to 100 characters).'), 400
    if len(loss_reason) > 200:
        return jsonify(status='error', message='Loss reason must be 200 characters or fewer.'), 400

    from services.models import SavedFormula
    from routes.nutrition import release_check
    try:
        formula_id = int(data.get('formula_id'))
    except (TypeError, ValueError):
        return jsonify(status='error', message='Choose a released saved formula from the Formulation Lab.'), 400
    saved = db.session.get(SavedFormula, formula_id)
    if saved is None or saved.name.lower() != formula_name.lower():
        return jsonify(status='error', message='The selected saved formula does not match this production run.'), 409
    if saved.is_archived:
        return jsonify(status='error', message='Formula "%s" is archived. Restore it from the Formula Library before using it in production.' % saved.name), 409
    gate = release_check(saved)
    gate_status, gate_reasons, override_by, override_reason = 'PASS', None, None, None
    if not gate['ok']:
        gate_reasons = ' '.join(gate['reasons'])[:2000]
        blocked_msg = 'Formula "%s" is blocked: %s' % (saved.name, ' '.join(gate['reasons'][:4]))
        mode = str(current_app.config.get('FORMULA_GATE_MODE', 'enforce')).lower()
        reason = str(data.get('override_reason') or '').strip()
        if mode == 'grace':
            gate_status, override_by, override_reason = 'GRACE', g.user.username, (reason[:200] or None)
        elif data.get('override'):
            if getattr(g.user, 'role', None) != 'admin':
                return jsonify(status='error', message=blocked_msg + ' Only an admin can release a blocked formula.'), 403
            if len(reason) < 10:
                return jsonify(status='error', message='Give a reason (at least 10 characters) to release a blocked formula.'), 400
            gate_status, override_by, override_reason = 'OVERRIDDEN', g.user.username, reason[:200]
        else:
            return jsonify(status='error', message=blocked_msg, can_override=getattr(g.user, 'role', None) == 'admin'), 409
    try:
        location = resolve_location(data.get('location_id'))
        output_id = int(data.get('output_ingredient_id'))
        planned_output = _positive_number(data.get('planned_output_kg'), 'Planned output')
        actual_output = _positive_number(data.get('actual_output_kg'), 'Actual output')
        raw_lines = data.get('inputs')
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ValueError('Add at least one ingredient to the batch.')

        inputs = []
        for index, raw in enumerate(raw_lines, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f'Ingredient row {index} is invalid.')
            ingredient_id = int(raw.get('ingredient_id'))
            planned_qty = _positive_number(raw.get('planned_qty_kg', 0), f'Planned quantity on row {index}', allow_zero=True)
            actual_qty = _positive_number(raw.get('actual_qty_kg'), f'Actual quantity on row {index}')
            inputs.append((ingredient_id, planned_qty, actual_qty))

        ingredient_ids = sorted({row[0] for row in inputs})
        locked_ids = sorted(set(ingredient_ids) | {output_id})
        ingredients = (FeedIngredient.query.filter(FeedIngredient.id.in_(locked_ids))
                       .order_by(FeedIngredient.id).with_for_update().all())
        by_id = {item.id: item for item in ingredients}
        if len(by_id) != len(locked_ids):
            raise ValueError('One or more input ingredients were not found.')
        output_item = by_id.get(output_id)
        if not output_item:
            raise ValueError('Output item not found.')
        if output_item.category != 'Finished Feed':
            raise ValueError('Choose a Finished Feed item as the batch output.')
        for ingredient_id in ingredient_ids:
            if not (by_id[ingredient_id].category or '').startswith('Raw'):
                raise ValueError(f'{by_id[ingredient_id].name} is not a raw ingredient.')

        requested_by_item = {}
        for ingredient_id, _, actual_qty in inputs:
            requested_by_item[ingredient_id] = requested_by_item.get(ingredient_id, 0.0) + actual_qty
        for ingredient_id, requested in requested_by_item.items():
            available = location_stock(location.id, ingredient_id, lock=True).quantity_kg or 0.0
            if requested > available + 0.000001:
                raise ValueError(
                    f'Insufficient stock for {by_id[ingredient_id].name}. '
                    f'Available: {available:.2f} kg; required: {requested:.2f} kg.'
                )

        input_total = sum(row[2] for row in inputs)
        planned_total = sum(row[1] for row in inputs)
        expected = {line.ingredient_id: float(line.pct) for line in saved.lines}
        if planned_total <= 0 or set(expected) != {row[0] for row in inputs}:
            raise ValueError('Planned batch ingredients must match the selected released formula.')
        for ingredient_id, planned_qty, _actual_qty in inputs:
            expected_qty = planned_total * expected.get(ingredient_id, 0.0) / 100.0
            if abs(planned_qty - expected_qty) > max(0.05, planned_total * 0.0005):
                raise ValueError(f'Planned quantity for {by_id[ingredient_id].name} does not match the saved formula.')
        if actual_output > input_total + 0.01:
            raise ValueError('Actual output exceeds total ingredient input. Verify the scale readings and include every material added to the batch.')
        loss_kg = max(0.0, input_total - actual_output)
        loss_pct = (loss_kg / input_total * 100.0) if input_total else 0.0
        if loss_kg > 0.01 and not loss_reason:
            raise ValueError('Enter a reason for the batch loss.')

        # Conversion cost per kg of finished feed (labour, power, pelleting, bags). A figure typed on the batch wins;
        # otherwise the finished item's default manual cost is used; otherwise nothing is added.
        raw_rate = data.get('conversion_cost_per_kg')
        if raw_rate not in (None, ''):
            conversion_rate = _positive_number(raw_rate, 'Conversion cost per kg', allow_zero=True)
            if conversion_rate > MAX_CONVERSION_COST_PER_KG:
                raise ValueError('Conversion cost per kg looks too high (limit KSh %g). Check the figure.' % MAX_CONVERSION_COST_PER_KG)
            conversion_source = 'MANUAL'
        elif (output_item.manual_cost_per_kg or 0.0) > 0:
            conversion_rate, conversion_source = float(output_item.manual_cost_per_kg), 'ITEM_DEFAULT'
        else:
            conversion_rate, conversion_source = 0.0, 'NONE'
        conversion_total = round(conversion_rate * actual_output, 2)

        batch_no = f'BATCH-{uuid.uuid4().hex[:10].upper()}'
        run = ProductionRun(
            batch_no=batch_no,
            formula_name=formula_name,
            output_ingredient_id=output_item.id,
            planned_output_kg=planned_output,
            actual_output_kg=actual_output,
            total_input_kg=input_total,
            loss_kg=loss_kg,
            loss_pct=loss_pct,
            loss_reason=loss_reason or None,
            created_by=g.user.username,
            created_at=datetime.utcnow(),
            location_id=location.id,
            formula_id=saved.id,
            gate_status=gate_status,
            gate_reasons=gate_reasons,
            override_by=override_by,
            override_reason=override_reason,
            conversion_cost_per_kg=conversion_rate,
            conversion_cost_total=conversion_total,
            conversion_cost_source=conversion_source,
        )
        db.session.add(run)
        db.session.flush()

        input_cost = 0.0
        for ingredient_id, planned_qty, actual_qty in inputs:
            ingredient = by_id[ingredient_id]
            input_stock = location_stock(location.id, ingredient.id, lock=True)
            unit_cost = input_stock.unit_cost_per_kg or 0.0
            line_cost = round(actual_qty * unit_cost, 2)
            input_cost += line_cost
            change_stock(location.id, ingredient, -actual_qty, 'PRODUCTION_CONSUMPTION', batch_no)
            db.session.add(ProductionRunLine(
                production_run_id=run.id,
                ingredient_id=ingredient_id,
                planned_qty_kg=planned_qty,
                actual_qty_kg=actual_qty,
                cost_per_kg=unit_cost,
                line_cost=line_cost,
            ))

        input_cost = round(input_cost, 2)
        loss_cost = round(input_cost * loss_kg / input_total, 2) if input_total else 0.0
        # Finished feed carries the ingredients that survived plus the conversion cost of making it.
        output_cost = round(input_cost - loss_cost + conversion_total, 2)
        receive_stock(location.id, output_item, actual_output, output_cost / actual_output,
                      'PRODUCTION_OUTPUT', batch_no)
        run.total_input_cost = input_cost
        run.loss_cost = loss_cost
        run.output_cost_per_kg = round(output_cost / actual_output, 4)
        from services.ledger_service import post_gl_transaction
        # Finished goods in + production loss = raw materials out + conversion cost absorbed.
        # 5380 is a credit-balance expense account: the real bills (wages, power) are booked as expenses when paid;
        # this credit moves their share into the stock cost so margins are not overstated. Zero legs are skipped.
        post_gl_transaction(batch_no, [('1200', output_cost, 0.0), ('5100', loss_cost, 0.0),
                                       ('1200', 0.0, input_cost), ('5380', 0.0, conversion_total)],
                            'PRODUCTION', run.id, skip_zero=True)
        db.session.commit()
    except (TypeError, ValueError) as exc:
        db.session.rollback()
        return error_response(exc)
    except Exception:
        db.session.rollback()
        return jsonify(status='error', message='Could not record the production batch.'), 500

    return jsonify(
        status='success',
        batch_no=batch_no,
        total_input_kg=round(input_total, 2),
        actual_output_kg=round(actual_output, 2),
        loss_kg=round(loss_kg, 2),
        loss_pct=round(loss_pct, 2),
        yield_gain_kg=round(max(0.0, actual_output - input_total), 2),
        total_input_cost=round(input_cost, 2),
        conversion_cost_per_kg=round(conversion_rate, 4),
        conversion_cost_total=conversion_total,
        output_cost_per_kg=round(output_cost / actual_output, 4),
        gate_status=gate_status,
    )


@factory_bp.route('/api/factory/items/<int:item_id>/manual-cost', methods=['POST'])
@roles_required('admin')
def set_manual_cost(item_id):
    """Set or clear an item's manual cost per kg. Raw material: the replacement cost used for formula costing and
    repricing alerts. Finished feed: the default conversion cost per kg added at production.
    It never touches stock valuation or the ledger. Send cost_per_kg null (or empty) to clear it."""
    data = request.get_json(silent=True) or {}
    item = db.session.get(FeedIngredient, item_id)
    if not item:
        return jsonify(status='error', message='Item not found.'), 404
    raw = data.get('cost_per_kg')
    note = str(data.get('note') or '').strip()[:200]
    if any(ch in note for ch in '<>'):
        return jsonify(status='error', message='Invalid note.'), 400
    try:
        if raw in (None, ''):
            item.manual_cost_per_kg, item.manual_cost_note, item.manual_cost_set_at = None, None, None
        else:
            value = _positive_number(raw, 'Manual cost per kg')
            if value > (MAX_CONVERSION_COST_PER_KG if item.category == 'Finished Feed' else 10000):
                raise ValueError('That cost per kg looks too high. Check the figure.')
            item.manual_cost_per_kg, item.manual_cost_note, item.manual_cost_set_at = value, note or None, datetime.utcnow()
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return error_response(exc)
    return jsonify(status='success', id=item.id, name=item.name, manual_cost_per_kg=item.manual_cost_per_kg)


@factory_bp.route('/api/factory/production-runs', methods=['GET'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def production_run_history():
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    runs = ProductionRun.query.filter_by(location_id=location.id).order_by(ProductionRun.created_at.desc()).limit(100).all()
    item_names = {item.id: item.name for item in FeedIngredient.query.all()}
    return jsonify([{
        'batch_no': run.batch_no,
        'formula_name': run.formula_name,
        'output_item': item_names.get(run.output_ingredient_id, 'Unknown'),
        'planned_output_kg': round(run.planned_output_kg, 2),
        'actual_output_kg': round(run.actual_output_kg, 2),
        'output_variance_kg': round(run.actual_output_kg - run.planned_output_kg, 2),
        'total_input_kg': round(run.total_input_kg, 2),
        'loss_kg': round(run.loss_kg, 2),
        'loss_pct': round(run.loss_pct, 2),
        'loss_reason': run.loss_reason or '',
        'total_input_cost': round(run.total_input_cost, 2),
        'loss_cost': round(run.loss_cost, 2),
        'conversion_cost_per_kg': round(run.conversion_cost_per_kg or 0.0, 4),
        'conversion_cost_total': round(run.conversion_cost_total or 0.0, 2),
        'conversion_cost_source': run.conversion_cost_source or '',
        'output_cost_per_kg': round(run.output_cost_per_kg, 4) if run.output_cost_per_kg is not None else (
            round(((run.total_input_cost or 0.0) - (run.loss_cost or 0.0)) / run.actual_output_kg, 4) if run.actual_output_kg else None),
        'created_by': run.created_by or '',
        'created_at': run.created_at.strftime('%Y-%m-%d %H:%M') if run.created_at else '',
        'gate_status': run.gate_status or '',
        'override_by': run.override_by or '',
        'override_reason': run.override_reason or '',
        'gate_reasons': run.gate_reasons or '',
    } for run in runs])


@factory_bp.route('/api/factory/production-runs/<batch_no>/lines', methods=['GET'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def production_run_lines(batch_no):
    try:
        location = resolve_location(request.args.get('location_id'))
    except ValueError as exc:
        return error_response(exc)
    run = ProductionRun.query.filter_by(batch_no=batch_no, location_id=location.id).first()
    if not run:
        return jsonify(status='error', message='Production batch not found.'), 404
    rows = (db.session.query(ProductionRunLine, FeedIngredient.name)
            .join(FeedIngredient, FeedIngredient.id == ProductionRunLine.ingredient_id)
            .filter(ProductionRunLine.production_run_id == run.id)
            .order_by(ProductionRunLine.id).all())
    return jsonify([{
        'ingredient': name,
        'planned_qty_kg': round(line.planned_qty_kg, 2),
        'actual_qty_kg': round(line.actual_qty_kg, 2),
        'variance_kg': round(line.actual_qty_kg - line.planned_qty_kg, 2),
        'cost_per_kg': round(line.cost_per_kg, 2),
        'line_cost': round(line.line_cost, 2),
    } for line, name in rows])


def _current_costs(ids=None):
    """Cost per kg at the user's outlet (falls back to the item cost), like the Ration Formulator."""
    from services.models import LocationStock
    q = FeedIngredient.query
    if ids is not None:
        q = q.filter(FeedIngredient.id.in_(list(ids)))
    items = q.all()
    stocks = {}
    try:
        loc = resolve_location(request.args.get('location_id'))
        stocks = {r.ingredient_id: r for r in LocationStock.query.filter_by(location_id=loc.id).all()}
    except ValueError:
        pass
    out = {}
    for i in items:
        st = stocks.get(i.id)
        cost = st.unit_cost_per_kg if st and (st.unit_cost_per_kg or 0) > 0 else (i.cost_per_kg or 0.0)
        if (i.category or '').startswith('Raw') and (i.manual_cost_per_kg or 0) > 0:
            cost = i.manual_cost_per_kg      # admin-set replacement cost beats the stock average for formula costing
        out[i.id] = float(cost or 0.0)
    return out


def _formula_json(fm, costs):
    lines, unpriced, weighted = [], [], 0.0
    for ln in fm.lines:
        ing = db.session.get(FeedIngredient, ln.ingredient_id)
        manual = ln.manual_cost if (ln.manual_cost or 0) > 0 else None
        c = manual if manual is not None else costs.get(ln.ingredient_id, 0.0)
        if c <= 0:
            unpriced.append(ing.name if ing else '?')
        weighted += ln.pct * c
        lines.append({'ingredient_id': ln.ingredient_id,
                      'ingredient_name': ing.name if ing else '?',
                      'pct': ln.pct, 'cost_per_kg': round(c, 2),
                      'manual_cost': manual, 'is_manual': manual is not None})
    total = sum(l['pct'] for l in lines)
    from routes.nutrition import release_check
    gate = release_check(fm)
    return {'id': fm.id, 'name': fm.name, 'notes': fm.notes or '', 'is_archived': bool(fm.is_archived),
            'archived_at': fm.archived_at.isoformat() if fm.archived_at else None, 'controlled': gate.get('controlled', False),
            'releasable': gate.get('ok', False), 'release_reasons': gate.get('reasons', []),
            'gate_mode': str(current_app.config.get('FORMULA_GATE_MODE', 'enforce')).lower(),
            'total_pct': round(total, 4), 'lines': lines,
            'cost_per_kg': round(weighted / total, 2) if total else 0.0,
            'unpriced': unpriced}


@factory_bp.route('/api/factory/formulas', methods=['GET'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def list_saved_formulas():
    from services.models import SavedFormula
    q = SavedFormula.query
    if request.args.get('include_archived') != '1':      # pickers and production only ever see active formulas
        q = q.filter(SavedFormula.is_archived.is_(False))
    fms = q.order_by(SavedFormula.name).all()
    ids = {ln.ingredient_id for fm in fms for ln in fm.lines}
    costs = _current_costs(ids)
    return jsonify([_formula_json(fm, costs) for fm in fms])


@factory_bp.route('/api/factory/ingredient-costs', methods=['GET'])
@roles_required('admin', 'accountant', 'warehouse', 'factory')
def formula_ingredient_costs():
    raw = FeedIngredient.query.filter(FeedIngredient.category.ilike('%raw%')).all()
    costs = _current_costs({i.id for i in raw})
    return jsonify({str(k): round(v, 2) for k, v in costs.items()})


def _clean_formula(data):
    name = str(data.get('name') or '').strip()
    if not name or len(name) > 100:
        raise ValueError('Give the formula a name (up to 100 characters).')
    notes = str(data.get('notes') or '').strip()[:300]
    raw_lines = data.get('lines')
    if not isinstance(raw_lines, list) or not raw_lines or len(raw_lines) > 60:
        raise ValueError('Add at least one ingredient.')
    seen, lines = set(), []
    for ln in raw_lines:
        try:
            iid = int(ln.get('ingredient_id'))
            pct = float(ln.get('pct'))
            raw_cost = ln.get('manual_cost')
            manual = None if raw_cost in (None, '') else float(raw_cost)
        except (TypeError, ValueError, AttributeError):
            raise ValueError('Every line needs an ingredient, a percentage and (optionally) a numeric cost.')
        if manual is not None and (not math.isfinite(manual) or manual < 0 or manual > 100000):
            raise ValueError('A manual cost must be a number from 0 to 100000 KSh per kg.')
        if manual is not None and manual == 0:
            manual = None                                   # 0 means "use the live cost"
        
        if not math.isfinite(pct) or pct <= 0 or pct > 100:
            raise ValueError('Percentages must be above 0 and at most 100.')
        if iid in seen:
            raise ValueError('An ingredient appears twice. Combine it into one line.')
        ing = db.session.get(FeedIngredient, iid)
        if not ing or 'raw' not in (ing.category or '').lower():
            raise ValueError('Every ingredient must be a Raw item.')
        seen.add(iid)
        lines.append((iid, round(pct, 4), None if manual is None else round(manual, 4)))
    total = sum(p for _, p, _m in lines)
    if abs(total - 100.0) > 0.1:
        raise ValueError('Percentages add up to %.3f%%. They must total 100%% (within 0.1).' % total)
    return name, notes, lines


@factory_bp.route('/api/factory/formulas', methods=['POST'])
@roles_required('admin', 'factory')
def save_formula():
    from sqlalchemy.exc import IntegrityError
    from services.models import SavedFormula, SavedFormulaLine
    data = request.get_json(silent=True) or {}
    try:
        name, notes, lines = _clean_formula(data)
    except ValueError as exc:
        return error_response(exc)
    same_name = SavedFormula.query.filter(db.func.lower(SavedFormula.name) == name.lower()).first()
    fm = None
    if data.get('id') not in (None, ''):
        fm = db.session.get(SavedFormula, int(data['id']))
        if not fm:
            return jsonify(status='error', message='That formula no longer exists.'), 404
        if same_name and same_name.id != fm.id:
            return jsonify(status='error', message='Another formula already uses that name.'), 409
    elif same_name:
        existing = {l.ingredient_id: (round(l.pct, 4), l.manual_cost) for l in same_name.lines}
        if existing == {i: (p, m) for i, p, m in lines} and (same_name.notes or '') == notes:
            return jsonify(status='success', id=same_name.id, duplicate=True)  # safe retry
        return jsonify(status='error', message='A formula with this name already exists. Open it from the list to edit.'), 409
    try:
        if fm is None:
            fm = SavedFormula(name=name, notes=notes)
            db.session.add(fm)
        else:
            fm.name, fm.notes = name, notes
            fm.lines = []
            db.session.flush()
        for iid, pct, manual in lines:
            fm.lines.append(SavedFormulaLine(ingredient_id=iid, pct=pct, manual_cost=manual))
        db.session.commit()
        return jsonify(status='success', id=fm.id)
    except IntegrityError:
        db.session.rollback()
        return jsonify(status='error', message='A formula with this name already exists.'), 409
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)


@factory_bp.route('/api/factory/formulas/<int:formula_id>/archive', methods=['POST'])
@roles_required('admin', 'factory')
def archive_formula(formula_id):
    from services.models import SavedFormula
    fm = SavedFormula.query.get_or_404(formula_id)
    if not fm.is_archived:
        fm.is_archived, fm.archived_at = True, datetime.utcnow()
        db.session.commit()
    return jsonify(status='success', id=fm.id, is_archived=True)


@factory_bp.route('/api/factory/formulas/<int:formula_id>/restore', methods=['POST'])
@roles_required('admin', 'factory')
def restore_formula(formula_id):
    from services.models import SavedFormula
    fm = SavedFormula.query.get_or_404(formula_id)
    if fm.is_archived:
        fm.is_archived, fm.archived_at = False, None
        db.session.commit()
    return jsonify(status='success', id=fm.id, is_archived=False)


@factory_bp.route('/api/factory/formulas/<int:formula_id>', methods=['DELETE'])
@roles_required('admin')
def delete_formula(formula_id):
    from services.models import SavedFormula
    fm = SavedFormula.query.get_or_404(formula_id)
    db.session.delete(fm)
    db.session.commit()
    return jsonify(status='success')


_ING_HEADERS = {'ingredient', 'ingredients', 'item', 'items', 'raw material', 'raw materials', 'name', 'feedstuff'}
_PCT_HEADERS = {'%', 'percent', 'percentage', 'pct', 'inclusion', 'inclusion %', 'inclusion%', '% inclusion', 'amount', 'amount %', 'amount%'}
_SKIP_HEADERS = {'cost', 'price', 'min', 'min.', 'max', 'max.', 'notes', 'note', 'unit', 'units', '$/cwt', 'kes', 'ksh'}
_XL_ERRORS = {'#VALUE!', '#REF!', '#N/A', '#NAME?', '#DIV/0!', '#NULL!', '#NUM!'}
_GENERIC_SHEETS = {'sheet', 'sheet1', 'sheet2', 'formulate', 'formula', 'formulas', 'data'}


def _xl_num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    s = str(v).strip().replace(',', '')
    if s.endswith('%'):
        s = s[:-1]
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _parse_sheet(ws, default_name):
    rows = list(ws.iter_rows(min_row=1, max_row=400, max_col=40, values_only=True))
    hdr_i = ing_c = None
    for i, row in enumerate(rows[:20]):
        for c, v in enumerate(row):
            if isinstance(v, str) and v.strip().lower() in _ING_HEADERS:
                hdr_i, ing_c = i, c
                break
        if hdr_i is not None:
            break
    if hdr_i is None:
        return []
    header = rows[hdr_i]
    pct_cols = [c for c, v in enumerate(header)
                if c > ing_c and isinstance(v, str) and v.strip().lower() in _PCT_HEADERS]
    if pct_cols:
        cols = [(pct_cols[0], default_name)]
    else:
        cols = [(c, str(v).strip()) for c, v in enumerate(header)
                if c > ing_c and isinstance(v, str) and v.strip() and v.strip().lower() not in _SKIP_HEADERS]
    out = []
    for col, name in cols:
        merged = {}
        damaged = False
        for row in rows[hdr_i + 1:]:
            if ing_c >= len(row):
                continue
            n = row[ing_c]
            cell = row[col] if col < len(row) else None
            if (isinstance(n, str) and n.strip().upper() in _XL_ERRORS) or (isinstance(cell, str) and cell.strip().upper() in _XL_ERRORS):
                damaged = True
                continue
            if not isinstance(n, str) or not n.strip():
                continue
            if n.strip().lower() in ('total', 'totals', 'sum'):
                break
            pct = _xl_num(row[col]) if col < len(row) else None
            if pct is None or pct <= 0:
                continue
            key = n.strip()
            merged[key] = merged.get(key, 0.0) + pct
        if not merged:
            continue
        total = sum(merged.values())
        if 0.99 <= total <= 1.01:  # file stores fractions (0.5 = 50%)
            merged = {k: round(v * 100, 4) for k, v in merged.items()}
        out.append({'name': name, 'damaged': damaged,
                    'lines': [{'source_name': k, 'pct': round(v, 4)} for k, v in merged.items()]})
    return out


def _norm_name(s):
    import re
    return re.sub(r'[^a-z0-9]', '', str(s).lower())


@factory_bp.route('/api/factory/formulas/import-preview', methods=['POST'])
@roles_required('admin', 'factory')
def import_formulas_preview():
    import io, difflib, os
    from services.models import SavedFormula, FormulaAlias
    f = request.files.get('file')
    if not f or not (f.filename or '').lower().endswith('.xlsx'):
        return jsonify(status='error', message='Upload an Excel .xlsx file (File > Save As > Excel Workbook).'), 400
    blob = f.read(2 * 1024 * 1024 + 1)
    if len(blob) > 2 * 1024 * 1024:
        return jsonify(status='error', message='That file is larger than 2 MB.'), 400
    try:
        import openpyxl
    except ImportError:
        return jsonify(status='error', message='The server is missing openpyxl. In a PythonAnywhere console run: pip install openpyxl  then press Reload.'), 500
    try:
        wb = openpyxl.load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    except Exception:
        return jsonify(status='error', message='Could not read this file. Save it again as .xlsx and retry.'), 400

    stem = os.path.splitext(os.path.basename(f.filename))[0].replace('_', ' ').replace('-', ' ').strip().title() or 'Imported formula'
    formulas = []
    for ws in wb.worksheets[:10]:
        title = (ws.title or '').strip()
        default = stem if title.lower() in _GENERIC_SHEETS else title
        formulas.extend(_parse_sheet(ws, default))
    skipped, seen_sigs, kept = [], set(), []
    for fm in formulas:
        sig = tuple(sorted((_norm_name(l['source_name']), round(l['pct'], 3)) for l in fm['lines']))
        if fm.get('damaged'):
            skipped.append('"%s" skipped: it contains Excel errors (like #VALUE!), so some ingredients are missing.' % fm['name'])
        elif sig in seen_sigs:
            skipped.append('"%s" skipped: identical to another formula in the file.' % fm['name'])
        else:
            seen_sigs.add(sig)
            kept.append(fm)
    formulas = kept
    if not formulas:
        return jsonify(status='error', message='No usable formula found. The sheet needs an "Ingredient" column and a "%" (or "Amount") column, or one column per formula.'), 400

    raw = [i for i in FeedIngredient.query.all() if 'raw' in (i.category or '').lower()]
    by_norm = {_norm_name(i.name): i for i in raw}
    aliases = {a.alias: a.ingredient_id for a in FormulaAlias.query.all()}
    raw_ids = {i.id: i for i in raw}
    existing = {fm.name.lower() for fm in SavedFormula.query.all()}
    used_names = set()
    for fm in formulas[:30]:
        base, n = fm['name'], 2
        while fm['name'].lower() in used_names:
            fm['name'] = '%s %d' % (base, n)
            n += 1
        used_names.add(fm['name'].lower())
        fm['exists'] = fm['name'].lower() in existing
        for ln in fm['lines']:
            key = _norm_name(ln['source_name'])
            ln['match_id'], ln['suggested'] = None, False
            if aliases.get(key) in raw_ids:
                ln['match_id'] = aliases[key]
            elif key in by_norm:
                ln['match_id'] = by_norm[key].id
            else:
                close = difflib.get_close_matches(key, list(by_norm.keys()), n=1, cutoff=0.8)
                if close:
                    ln['match_id'], ln['suggested'] = by_norm[close[0]].id, True
        fm['total_pct'] = round(sum(l['pct'] for l in fm['lines']), 4)
    return jsonify(status='success', formulas=formulas[:30], skipped=skipped)


@factory_bp.route('/api/factory/formula-aliases', methods=['POST'])
@roles_required('admin', 'factory')
def save_formula_aliases():
    from services.models import FormulaAlias
    pairs = (request.get_json(silent=True) or {}).get('aliases') or []
    saved = 0
    for p in pairs[:200]:
        try:
            ing = db.session.get(FeedIngredient, int(p.get('ingredient_id')))
        except (TypeError, ValueError, AttributeError):
            continue
        key = _norm_name(p.get('alias') or '')
        if not key or len(key) > 150 or not ing or 'raw' not in (ing.category or '').lower():
            continue
        row = FormulaAlias.query.filter_by(alias=key).first()
        if row:
            row.ingredient_id = ing.id
        else:
            db.session.add(FormulaAlias(alias=key, ingredient_id=ing.id))
        saved += 1
    db.session.commit()
    return jsonify(status='success', saved=saved)
