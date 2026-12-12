import os

from flask import Flask, g, jsonify, redirect, render_template, request, send_from_directory
from flask_migrate import Migrate

from services.db import db, init_db
from services.ledger_service import install_ledger_guard
from services.models import Location
from routes.auth import auth_bp, init_auth, roles_required, ALL_STAFF
from routes.retail import retail_bp
from routes.payables import payables_bp
from routes.factory import factory_bp
from routes.pos import pos_bp
from routes.po import po_bp
from routes.reports import reports_bp
from routes.analytics import analytics_bp
from routes.nutrition import nutrition_bp


def create_app(config=None):
    app = Flask(__name__)
    base_dir = os.path.abspath(os.path.dirname(__file__))
    app.config.update(
        SECRET_KEY=os.environ.get('SECRET_KEY'),
        SQLALCHEMY_DATABASE_URI=os.getenv(
            'DATABASE_URL', 'sqlite:///' + os.path.join(base_dir, 'emining_erp.db')),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        # 'enforce' (default): a blocked formula needs an admin override with a reason, per batch.
        # 'grace': blocked formulas may be produced by any production role while the system is being finished;
        # every such batch is still stamped GRACE with the reasons. Set the environment variable to 'grace' and reload.
        FORMULA_GATE_MODE=os.environ.get('FORMULA_GATE_MODE', 'enforce').strip().lower(),
    )
    if config:
        app.config.update(config)
    if not app.config.get('SECRET_KEY'):
        raise RuntimeError('Set SECRET_KEY before starting the ERP.')

    @app.context_processor
    def static_versions():
        # Version query string = file modified time, so browsers never keep a stale copy of the UI files.
        def asset_v(rel):
            try:
                return int(os.path.getmtime(os.path.join(app.static_folder, rel)))
            except OSError:
                return 0
        return {'asset_v': asset_v}

    install_ledger_guard()
    init_db(app)
    with app.app_context():
        from services import formulation_engine
        formulation_engine.seed_nutrients()
        formulation_engine.seed_templates()
    Migrate(app, db)
    app.register_blueprint(auth_bp)
    app.register_blueprint(retail_bp)
    app.register_blueprint(payables_bp)
    app.register_blueprint(factory_bp)
    app.register_blueprint(pos_bp)
    app.register_blueprint(po_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(analytics_bp)
    app.register_blueprint(nutrition_bp)
    from routes.receipts import receipts_bp
    app.register_blueprint(receipts_bp)
    init_auth(app)

    @app.route('/service-worker.js')
    def service_worker_script():
        response = send_from_directory(app.static_folder, 'service-worker.js', mimetype='application/javascript')
        response.headers['Service-Worker-Allowed'] = '/'
        return response

    @app.route('/')
    @roles_required(*ALL_STAFF)
    def dashboard():
        if g.user.role == 'investor':
            return redirect('/investor')
        return render_template('dashboard.html')

    @app.route('/investor')
    @roles_required('admin', 'accountant')      # an investor is checked as an accountant, but only for reads
    def investor_page():
        return render_template('investor.html')

    @app.route('/api/locations', methods=['GET'])
    @roles_required(*ALL_STAFF)
    def get_locations():
        locations = Location.query.order_by(Location.name).all()
        return jsonify([{'id': loc.id, 'name': loc.name, 'code': loc.code,
                         'type': loc.location_type} for loc in locations])

    @app.route('/api/admin/locations', methods=['POST'])
    @roles_required('admin')
    def create_location():
        data = request.get_json(silent=True) or {}
        name = str(data.get('name') or '').strip()
        code = str(data.get('code') or '').strip().upper()
        kind = str(data.get('type') or '').strip().upper()
        if (not name or len(name) > 100 or not code or len(code) > 20
                or kind not in ('FACTORY', 'BRANCH_STORE', 'RETAIL_OUTLET', 'WAREHOUSE')
                or any(c in name + code for c in '<>')):
            return jsonify(status='error', message='Enter a valid outlet name, unique code, and supported type.'), 400
        if Location.query.filter(db.func.lower(Location.code) == code.lower()).first():
            return jsonify(status='error', message='That location code already exists.'), 400
        loc = Location(name=name, code=code, location_type=kind)
        db.session.add(loc)
        db.session.commit()
        return jsonify(status='success', id=loc.id, name=loc.name, code=loc.code, type=loc.location_type)

    return app


app = create_app()

if __name__ == '__main__':
    # Bind on the LAN by default so staff devices can reach a local ERP server
    # when the internet connection is down. Restrict HOST in deployments that
    # should only accept local connections.
    app.run(
        debug=os.environ.get('FLASK_DEBUG') == '1',
        host=os.environ.get('HOST', '0.0.0.0'),
        port=int(os.environ.get('PORT', '5000')),
    )
