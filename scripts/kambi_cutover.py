"""Builds Kambi's fresh-start database by asking questions, so no long command has to be typed.

    python3 scripts/kambi_cutover.py

It takes a fresh backup of the live database, asks for the counted balances and what is owed,
shows them back for a yes, then runs split_outlet.py --fresh. The live database is never changed.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)


def ask_amount(label, default=None):
    while True:
        hint = f' [{default:,.0f}]' if default is not None else ''
        raw = input(f'{label}{hint}: ').strip().replace(',', '').replace('KSh', '').replace('ksh', '').strip()
        if not raw and default is not None:
            return float(default)
        try:
            value = float(raw)
            if value < 0:
                print('  Enter zero or more. A balance cannot be negative.')
                continue
            return value
        except ValueError:
            print('  Numbers only, for example 12500')


def main():
    db = sys.argv[1] if len(sys.argv) > 1 else os.path.join(REPO, 'emining_erp.db')
    if not os.path.isfile(db):
        sys.exit(f'Stopped: live database not found at {db}')
    out = os.path.expanduser('~/kambi.db')
    print('\nKambi fresh start. Count the real money first. Nothing is changed until you say yes.\n')
    cash = ask_amount('Cash in hand (KSh)')
    mpesa = ask_amount('M-Pesa balance (KSh)')
    bank = ask_amount('Bank balance (KSh)')
    melvin = ask_amount('Owed to Melvin cherop (KSh)', 13523)
    pato = ask_amount('Owed to PATO MAIZE (KSh)', 292600)
    print('\n--- Check ---')
    print(f'Cash {cash:,.0f}   M-Pesa {mpesa:,.0f}   Bank {bank:,.0f}   (total {cash + mpesa + bank:,.0f})')
    print(f'Owed: Melvin cherop {melvin:,.0f}   PATO MAIZE {pato:,.0f}   (total {melvin + pato:,.0f})')
    if input('\nType yes to build Kambi\'s database: ').strip().lower() != 'yes':
        sys.exit('Stopped. Nothing changed.')
    if os.path.exists(out):
        if input(f'{out} already exists. Type yes to replace it: ').strip().lower() != 'yes':
            sys.exit('Stopped. Nothing changed.')
        os.remove(out)

    from pathlib import Path
    from backup_sqlite import backup
    backup_dir = Path(os.path.expanduser('~/backups'))
    snapshot = backup(Path(db), backup_dir)
    print(f'Fresh backup taken: {snapshot}\n')

    cmd = [sys.executable, os.path.join(HERE, 'split_outlet.py'), '--source', str(snapshot), '--outlet', 'KYM-01',
           '--out', out, '--fresh',
           '--owed', f'Melvin cherop={melvin:.2f}', '--owed', f'PATO MAIZE={pato:.2f}',
           '--set-balance', f'1000={cash:.2f}', '--set-balance', f'1010={mpesa:.2f}', '--set-balance', f'1020={bank:.2f}']
    sys.exit(subprocess.call(cmd))


if __name__ == '__main__':
    main()
