import getpass
import os
import sqlite3
from werkzeug.security import generate_password_hash

url = os.environ.get('DATABASE_URL', '')
path = url.replace('sqlite:///', '', 1) if url.startswith('sqlite:///') else 'emining_erp.db'
if not os.path.isfile(path):
    raise SystemExit(f'Database not found: {path}. Set DATABASE_URL first. Nothing changed.')
print('Using database:', path)
db = sqlite3.connect(path)
users = db.execute('SELECT id, username, role, location, active, locked_until FROM app_users').fetchall()
if not users:
    raise SystemExit('No users exist. Run create_user.py.')
for u in users:
    print(u)
name = input('Username to reset: ').strip().lower()
row = db.execute('SELECT role FROM app_users WHERE username=?', (name,)).fetchone()
if not row:
    raise SystemExit('No such user.')
role = row[0]
pw = getpass.getpass('New password/PIN (typing is hidden): ')
pw2 = getpass.getpass('Repeat it: ')
if pw != pw2:
    raise SystemExit('They did not match. Nothing changed.')
if role == 'investor':
    if len(pw) < 10 or pw.isdigit():
        raise SystemExit('Investor password: at least 10 characters and not only digits. Nothing changed.')
elif not pw.isdigit() or len(pw) != 4:
    raise SystemExit('PIN must be exactly four digits. Nothing changed.')
db.execute('UPDATE app_users SET password_hash=?, failed_attempts=0, locked_until=NULL, active=1 WHERE username=?',
           (generate_password_hash(pw), name))
db.commit()
print('Password reset for', name)
