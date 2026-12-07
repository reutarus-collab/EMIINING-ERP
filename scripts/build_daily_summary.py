"""Rebuild the daily summary table. Run it as a PythonAnywhere scheduled task, once a night after the shops close:

    cd ~/EMIINING-ERP && python3 scripts/build_daily_summary.py            # last 7 days
    python3 scripts/build_daily_summary.py 2026-10-02 2026-12-03           # a given span (backfill)

The last 7 days are rebuilt each time so a sale cancelled or refunded days later is picked up.
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import app                      # noqa: E402
from services import analytics           # noqa: E402


def main(argv):
    with app.app_context():
        today = analytics.today_local()
        if len(argv) >= 2:
            first, last = (datetime.strptime(a, '%Y-%m-%d').date() for a in argv[:2])
        else:
            first, last = today - timedelta(days=7), today
        n = analytics.rebuild_daily_summary(first, last)
        print('Rebuilt %s to %s: %d day rows.' % (first, last, n))


if __name__ == '__main__':
    main(sys.argv[1:])
