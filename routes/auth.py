import os
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import (Blueprint, request, session, redirect, url_for,
                   jsonify, g, abort, render_template_string)
from services.models import db, User, Location

auth_bp = Blueprint('auth', __name__)

OPEN_PATHS = ('/login', '/manifest.json', '/sw.js', '/service-worker.js')
FAILS = {}
MAX_FAILS = 5
WINDOW = 600  # seconds

ROLE_ALLOW = {
    'sales': ('/', '/api/me', '/api/customers', '/api/inventory',
              '/api/locations', '/api/products', '/api/pos', '/api/sales-history',
              '/api/stock', '/api/reports', '/api/dashboard', '/api/till', '/api/expenses', '/api/receipts',
              '/api/price-list.pdf'),
    'warehouse': ('/', '/api/me', '/api/inventory', '/api/locations', '/api/products',
                  '/api/po', '/api/suppliers', '/api/factory', '/api/stock', '/api/expenses',
                  '/api/nutrition/formulas',
                  '/api/till/current', '/api/till/open', '/api/till/close',
                  '/api/till/cash-movements', '/api/price-list.pdf',
                  '/api/customers', '/api/pos/checkout', '/api/receipts'),
    'factory': ('/', '/api/me', '/api/inventory', '/api/locations', '/api/products',
                '/api/po', '/api/suppliers',
                '/api/factory', '/api/formulate', '/api/nutrition', '/api/stock', '/api/customers',
                '/api/pos/checkout', '/api/till/current', '/api/till/open',
                '/api/till/close', '/api/till/cash-movements', '/api/reports/daily', '/api/dashboard',
                '/api/sales-history', '/api/expenses', '/api/customers', '/api/receipts', '/api/price-list.pdf'),
}

# Read-only investor role. Enforced here at the gate (GET/HEAD only, named paths only), so a route that
# forgets to name its roles still cannot be written to or reached by an investor.
INVESTOR_EXACT = ('/', '/investor', '/logout', '/api/me', '/api/locations', '/api/dashboard/trend',
                  '/api/reports/profit-loss', '/api/reports/trial-balance', '/api/reports/cash-flow',
                  '/api/sales-history/summary', '/api/sales-history/top-products', '/api/stock')
INVESTOR_PREFIX = ('/api/admin/payables',)

LOGIN_HTML = """<!doctype html>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Emining ERP</title>
<body style="font-family:sans-serif;max-width:320px;margin:15vh auto;padding:0 16px">
<h2>Emining ERP</h2>
{% if error %}<p style="color:#b00">{{ error }}</p>{% endif %}
<form method="post">
<input name="username" placeholder="Username" autocomplete="username" required
 style="width:100%;padding:10px;margin:6px 0"><br>
<input name="password" type="password" placeholder="PIN or password"
 autocomplete="current-password" required style="width:100%;padding:10px;margin:6px 0"><br>
<button style="width:100%;padding:10px">Log in</button>
</form>
<script>
/* Signing in must never expose the previous cashier's cached customers. Unsynced sales are kept. */
try {
  const req = indexedDB.open('emining-pos-offline-v1');
  req.onsuccess = () => {
    const db = req.result;
    if (db.objectStoreNames.contains('cache')) {
      const tx = db.transaction('cache', 'readwrite'); tx.objectStore('cache').clear();
      tx.oncomplete = tx.onerror = tx.onabort = () => db.close();
    } else { db.close(); }
  };
} catch (_) {}
</script>
</body>"""


def _ip():
    # X-Forwarded-For is supplied by the client unless a trusted proxy has
    # explicitly normalized it. Use the socket peer for this in-app throttle.
    return request.remote_addr or 'unknown'


def _blocked(ip):
    now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < WINDOW]
    return len(FAILS[ip]) >= MAX_FAILS


def _allowed(role, path):
    if role in ('admin', 'accountant'):
        return True
    if role == 'investor':
        if request.method not in ('GET', 'HEAD'):
            return False
        return path in INVESTOR_EXACT or any(path == p or path.startswith(p + '/') for p in INVESTOR_PREFIX)
    for p in ROLE_ALLOW.get(role, ()):
        if p == '/':
            if path == '/':
                return True
        elif path == p or path.startswith(p + '/'):
            return True
    return False


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        ip = _ip()
        if _blocked(ip):
            error = 'Too many attempts. Wait 10 minutes.'
        else:
            name = request.form.get('username', '').strip().lower()
            pw = request.form.get('password', '')
            u = User.query.filter_by(username=name).first()
            now = datetime.utcnow()
            if u and u.locked_until and u.locked_until > now:
                error = 'Account locked. Try again in 15 minutes.'
            elif u and u.active and u.check_password(pw):
                if u.role in ('sales', 'warehouse') and not (pw.isdigit() and (len(pw) == 4 or 6 <= len(pw) <= 8)):
                    error = 'Cashier and warehouse users sign in with a four-digit PIN. Ask an admin to reset yours.'
                else:
                    u.failed_attempts = 0
                    u.locked_until = None
                    db.session.commit()
                    session.clear()
                    session['user_id'] = u.id
                    session.permanent = True
                    nxt = request.args.get('next', '/')
                    if not nxt.startswith('/') or nxt.startswith('//'):
                        nxt = '/'
                    return redirect(nxt)
            else:
                if u:
                    u.failed_attempts = (u.failed_attempts or 0) + 1
                    if u.failed_attempts >= 5:
                        u.locked_until = now + timedelta(minutes=15)
                        u.failed_attempts = 0
                    db.session.commit()
                FAILS.setdefault(ip, []).append(time.time())
                error = 'Wrong username or password.'
    return render_template_string(LOGIN_HTML, error=error)


@auth_bp.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('auth.login'))


# Every route names the roles it serves. The path-prefix gate below is a first filter only;
# tests/test_rbac_matrix.py fails if any route is left without an explicit declaration.
ALL_STAFF = ('admin', 'accountant', 'sales', 'warehouse', 'factory')
PURCHASING_STAFF = ('admin', 'accountant', 'warehouse', 'factory')
SALES_FLOOR_STAFF = ('admin', 'accountant', 'sales', 'factory')


def roles_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            effective = 'accountant' if g.user.role == 'investor' else g.user.role   # reads only: see _allowed
            if effective not in roles:
                abort(403)
            return f(*a, **kw)
        wrapper.allowed_roles = frozenset(roles)
        return wrapper
    return deco


@auth_bp.route('/api/me')
@roles_required(*ALL_STAFF)
def me():
    from routes.pos import STAFF_CREDIT_LIMIT_MAX
    return jsonify(username=g.user.username, role=g.user.role,
                   location=g.user.location, location_id=g.user.location_id,
                   staff_credit_limit_max=STAFF_CREDIT_LIMIT_MAX)


@auth_bp.route('/api/admin/users', methods=['GET'])
@roles_required('admin')
def list_users_for_location_admin():
    return jsonify([{'id': u.id, 'username': u.username, 'full_name': u.full_name or '',
                     'role': u.role, 'location': u.location, 'active': bool(u.active)}
                    for u in User.query.order_by(User.username).all()])

@auth_bp.route('/api/admin/users/<int:user_id>/location', methods=['POST'])
@roles_required('admin')
def assign_user_location(user_id):
    data = request.get_json(silent=True) or {}
    user = db.session.get(User, user_id)
    try:
        location = db.session.get(Location, int(data.get('location_id')))
    except (TypeError, ValueError):
        location = None
    if not user or not location:
        return jsonify(status='error', message='Choose a valid user and outlet.'), 404
    user.location = location.code or str(location.id)
    user.location_id = location.id
    db.session.commit()
    return jsonify(status='success', username=user.username, location=location.name)


def init_auth(app):
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE') == '1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )

    @app.before_request
    def gate():
        if request.path in OPEN_PATHS or request.path.startswith('/static/'):
            return
        uid = session.get('user_id')
        u = db.session.get(User, uid) if uid else None
        if not u or not u.active:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify(error='auth_required'), 401
            return redirect(url_for('auth.login', next=request.path))
        g.user = u
        from services import business_hours
        if business_hours.enforced() and (request.path.startswith('/api/') or request.path == '/'):
            business_hours.sweep_stale_tills()      # tills left open past closing time are closed by the system
        if u.role == 'investor':
            # The ledger is not split by outlet, so company-wide statements are only safe to show when the
            # whole database is one outlet. Fail closed anywhere else (for example, the shared Emining database).
            from services.models import Location
            if Location.query.count() != 1 or not u.location_id:
                if request.path.startswith('/api/'):
                    return jsonify(error='forbidden', message='Investor logins only work on a single-outlet database.'), 403
                abort(403)
        if not _allowed(u.role, request.path):
            if request.path.startswith('/api/'):
                return jsonify(error='forbidden'), 403
            abort(403)
