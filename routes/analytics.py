"""Owner reports: debtor aging, daily summary, outlet comparison, repricing alerts, cost trends.
Admin and accountant only. Everything here reads; the one write is the daily-summary cache rebuild."""
from datetime import timedelta

from flask import Blueprint, jsonify, request

from routes.auth import roles_required
from services import analytics
from services.errors import error_response
from services.models import FeedIngredient, db

analytics_bp = Blueprint('analytics', __name__)
OWNERS = ('admin', 'accountant')


def _day(name, default):
    from datetime import datetime
    raw = request.args.get(name)
    if not raw:
        return default
    try:
        return datetime.strptime(raw[:10], '%Y-%m-%d').date()
    except ValueError:
        raise ValueError('Dates must look like 2026-12-31.')


def _location_arg():
    raw = request.args.get('location_id')
    if raw in (None, '', 'all'):
        return None
    try:
        return int(raw)
    except ValueError:
        raise ValueError('Invalid outlet.')


@analytics_bp.route('/api/reports/debtor-aging')
@roles_required(*OWNERS)
def debtor_aging():
    try:
        return jsonify(status='success', **analytics.debtor_aging(_location_arg()))
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/daily-summary')
@roles_required(*OWNERS)
def daily_summary():
    try:
        today = analytics.today_local()
        first, last = _day('from', today - timedelta(days=29)), _day('to', today)
        loc = _location_arg()
        rows = analytics.daily_summary(first, last, loc)
        return jsonify(status='success', period=[first.isoformat(), last.isoformat()],
                       totals=analytics._totals(rows), days=rows)
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/period-compare')
@roles_required(*OWNERS)
def period_compare():
    try:
        return jsonify(status='success', **analytics.period_compare(_location_arg()))
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/admin/daily-summary/rebuild', methods=['POST'])
@roles_required('admin')
def rebuild_summary():
    """Recompute stored daily rows, e.g. after a cancelled sale on an older day. Same job as the scheduled script."""
    data = request.get_json(silent=True) or {}
    try:
        from datetime import datetime
        today = analytics.today_local()
        parse = lambda k, d: datetime.strptime(str(data[k])[:10], '%Y-%m-%d').date() if data.get(k) else d
        first, last = parse('from', today - timedelta(days=7)), parse('to', today)
        n = analytics.rebuild_daily_summary(first, last)
        return jsonify(status='success', day_rows_written=n, period=[first.isoformat(), last.isoformat()])
    except Exception as exc:
        db.session.rollback()
        return error_response(exc)


@analytics_bp.route('/api/reports/outlet-comparison')
@roles_required(*OWNERS)
def outlet_comparison():
    try:
        return jsonify(status='success', **analytics.outlet_comparison(request.args.get('days', 30)))
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/repricing')
@roles_required(*OWNERS)
def repricing():
    try:
        rise = float(request.args.get('min_rise_pct', 3))
        target = request.args.get('target_margin_pct')
        target = float(target) if target not in (None, '') else None
        if not 0 <= rise <= 100 or (target is not None and not 0 <= target < 100):
            raise ValueError('Percentages must be between 0 and 100.')
        return jsonify(status='success', **analytics.repricing_report(rise, target))
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/cost-board')
@roles_required(*OWNERS)
def cost_board():
    try:
        return jsonify(status='success', items=analytics.cost_board())
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/formula-cost-trend')
@roles_required(*OWNERS)
def formula_cost_trend():
    try:
        return jsonify(status='success', **analytics.formula_cost_trend(request.args.get('formula'), request.args.get('days', 365)))
    except Exception as exc:
        return error_response(exc)


@analytics_bp.route('/api/reports/ingredient-price-trend/<int:item_id>')
@roles_required(*OWNERS)
def ingredient_price_trend(item_id):
    item = db.session.get(FeedIngredient, item_id)
    if not item:
        return jsonify(status='error', message='Item not found.'), 404
    return jsonify(status='success', item=item.name, receipts=analytics.ingredient_price_trend(item_id))
