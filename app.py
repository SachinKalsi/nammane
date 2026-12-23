import os
import math
import secrets
from datetime import datetime
from functools import wraps
from flask import Flask, request, jsonify, render_template
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
READ_PIN = os.environ.get('READ_PIN', '').strip()
WRITE_PIN = os.environ.get('WRITE_PIN', '').strip()
if not READ_PIN or not WRITE_PIN:
    # Never fall back to PINs that are published in this repo
    raise RuntimeError('READ_PIN and WRITE_PIN must be set (see .env.example)')

# Only set this when a reverse proxy (nginx, Caddy...) sits in front of the app.
# Without it every visitor shares the proxy's IP, and so shares one PIN lockout.
if os.environ.get('TRUST_PROXY') == '1':
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

from init_gsheets import TABLES
from services.google_svc import DataService, RecordNotFound

data_service = DataService()

# ---------------------------------------------------------
# AUTHENTICATION & RATE LIMITING
# ---------------------------------------------------------
import time

FAILED_ATTEMPTS = {}
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_TIME = 43200  # 12 hours in seconds

def get_client_ip():
    return request.remote_addr or 'unknown'

def get_lockout_time_remaining(ip):
    record = FAILED_ATTEMPTS.get(ip)
    if not record or not record.get('lockout_until'):
        return 0
    remaining = record['lockout_until'] - time.time()
    if remaining > 0:
        return remaining
    FAILED_ATTEMPTS.pop(ip, None)
    return 0

def format_time_remaining(seconds):
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    elif minutes > 0:
        return f"{minutes}m"
    return f"{int(seconds)}s"

def record_failed_attempt(ip, pin):
    # Count distinct guesses. Resending one stale PIN (an open tab after a PIN
    # change loads 7 lists at once) reveals nothing new and must not lock anyone out.
    record = FAILED_ATTEMPTS.get(ip, {'guesses': set(), 'lockout_until': None})
    record['guesses'].add(str(pin)[:32])
    if len(record['guesses']) >= MAX_FAILED_ATTEMPTS:
        record['lockout_until'] = time.time() + LOCKOUT_TIME
    FAILED_ATTEMPTS[ip] = record

def reset_failed_attempts(ip):
    FAILED_ATTEMPTS.pop(ip, None)

# ---------------------------------------------------------
# FILE LINK TOKENS
# ---------------------------------------------------------
# File links open in a new tab, so they cannot send the PIN header. They carry a
# signed, expiring token instead of the PIN itself, which would otherwise end up
# in browser history, server logs and any link a user shares.
FILE_TOKEN_MAX_AGE = 86400  # 24 hours
FILE_KEY_PATH = os.path.join(app.root_path, '.file_token_key')

def _load_file_key():
    # Kept on disk so that all gunicorn workers share it and restarts keep it
    try:
        fd = os.open(FILE_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as fh:
            fh.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    for _ in range(20):
        with open(FILE_KEY_PATH) as fh:
            key = fh.read().strip()
        if key:
            return key
        time.sleep(0.05)  # another worker is still writing it
    raise RuntimeError(f'{FILE_KEY_PATH} is empty; delete it and restart')

FILE_KEY = _load_file_key()

def _file_signer():
    # Changing either PIN revokes every link handed out before
    return URLSafeTimedSerializer(f'{FILE_KEY}:{READ_PIN}:{WRITE_PIN}', salt='nammane-file')

def valid_file_token(token):
    try:
        _file_signer().loads(token or '', max_age=FILE_TOKEN_MAX_AGE)
        return True
    except BadSignature:
        return False

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        ip = get_client_ip()
        remaining = get_lockout_time_remaining(ip)
        if remaining > 0:
            return jsonify({'error': f'Too many failed attempts. Please try again after {format_time_remaining(remaining)}.'}), 429

        pin = request.headers.get('X-Access-Pin')
        if not pin:
            return jsonify({'error': 'Unauthorized'}), 401
        if pin not in [READ_PIN, WRITE_PIN]:
            record_failed_attempt(ip, pin)
            return jsonify({'error': 'Unauthorized'}), 401
            
        reset_failed_attempts(ip)
        
        if request.method != 'GET' and pin != WRITE_PIN:
            return jsonify({'error': 'Forbidden - Write Role Required'}), 403
            
        return f(*args, **kwargs)
    return decorated_function

@app.route('/api/login', methods=['POST'])
def login():
    ip = get_client_ip()
    remaining = get_lockout_time_remaining(ip)
    if remaining > 0:
        return jsonify({'error': f'Too many failed attempts. Please try again after {format_time_remaining(remaining)}.'}), 429

    data = request.get_json(silent=True) or request.form.to_dict()
    pin = str(data.get('pin') or '')
    if pin == str(WRITE_PIN):
        reset_failed_attempts(ip)
        return jsonify({'success': True, 'role': 'write', 'file_token': _file_signer().dumps('file')})
    elif pin == str(READ_PIN):
        reset_failed_attempts(ip)
        return jsonify({'success': True, 'role': 'read', 'file_token': _file_signer().dumps('file')})

    if pin:
        record_failed_attempt(ip, pin)
    return jsonify({'error': 'Invalid PIN'}), 401

@app.route('/api/drive/proxy', methods=['GET'])
def proxy_drive_file():
    if not valid_file_token(request.args.get('token')):
        return "This link has expired. Reopen the file from Nammane.", 401

    link = request.args.get('link')
    if not link:
        return "Missing link", 400
    
    file_bytes, mime_type, drive_name = data_service.stream_file(link)
    if not file_bytes:
        return "File not found or unreadable", 404

    # Prefer the record name from the client; fall back to Drive filename
    requested_name = (request.args.get('name') or '').strip()
    download_name = requested_name or drive_name or 'document'

    mime_ext = {
        'application/pdf': '.pdf',
        'image/jpeg': '.jpg',
        'image/jpg': '.jpg',
        'image/png': '.png',
        'image/webp': '.webp',
        'image/gif': '.gif',
    }
    known_exts = tuple(mime_ext.values()) + ('.jpeg',)
    if not download_name.lower().endswith(known_exts):
        download_name += mime_ext.get(mime_type or '', '')

    # Sanitize for Content-Disposition (keep unicode via filename*)
    safe_name = "".join(c for c in download_name if c not in '<>:"/\\|?*\0').strip() or 'document'
    ascii_name = secure_filename(safe_name) or 'document'
    if mime_type and not ascii_name.lower().endswith(known_exts):
        ascii_name += mime_ext.get(mime_type, '')

    from urllib.parse import quote
    from flask import Response
    resp = Response(file_bytes, mimetype=mime_type)
    # Only render known-safe types on our own origin; anything else (HTML, SVG...)
    # could run script and read the saved PIN.
    wants_download = request.args.get('download') == '1'
    disposition = 'inline' if mime_type in mime_ext and not wants_download else 'attachment'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['Cache-Control'] = 'private, max-age=3600'
    resp.headers['Content-Disposition'] = (
        f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe_name)}"
    )
    return resp

# ---------------------------------------------------------
# ERRORS
# ---------------------------------------------------------

@app.errorhandler(RecordNotFound)
def handle_missing_record(_e):
    return jsonify({'error': 'This record no longer exists. It may have been deleted on another device.'}), 404

@app.errorhandler(Exception)
def handle_unexpected(e):
    if isinstance(e, HTTPException):
        return e
    app.logger.exception('Request failed: %s %s', request.method, request.path)
    return jsonify({'error': 'Something went wrong while talking to Google Sheets/Drive. Please try again.'}), 502

# ---------------------------------------------------------
# UI ROUTES
# ---------------------------------------------------------

@app.route('/')
def index():
    return render_template('index.html')

# ---------------------------------------------------------
# API ROUTES: PEOPLE
# ---------------------------------------------------------

@app.route('/api/people', methods=['GET'])
@login_required
def get_people():
    return jsonify(data_service.get_records('People'))

@app.route('/api/people', methods=['POST'])
@login_required
def create_person():
    data = request.get_json(silent=True) or request.form.to_dict()
    data_service.create_record('People', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/people/<person_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_person(person_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        data_service.update_record('People', person_id, data)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('People', person_id)
        return jsonify({'success': True})

# ---------------------------------------------------------
# API ROUTES: ENTRIES (Health)
# ---------------------------------------------------------

@app.route('/api/entries', methods=['GET'])
@login_required
def get_entries():
    return jsonify(data_service.get_records('Health_Entries'))

@app.route('/api/entries', methods=['POST'])
@login_required
def create_entry():
    data = request.get_json(silent=True) or request.form.to_dict()
    # Upload first: if Drive fails, no half-saved report is left behind
    links = data_service.upload_entry_files(data, request)
    data_service.create_record('Health_Entries', data)
    data_service.process_entry_attachments(data.get('id'), request, links)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/entries/<entry_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_entry(entry_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        links = data_service.upload_entry_files(data, request)
        data_service.update_record('Health_Entries', entry_id, data)
        data_service.process_entry_attachments(entry_id, request, links)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('Health_Entries', entry_id)
        for att in data_service.get_records('Health_Attachments'):
            if att.get('entry_id') == entry_id:
                data_service.delete_record('Health_Attachments', att['id'])
        return jsonify({'success': True})

@app.route('/api/entries/<entry_id>/full', methods=['GET'])
@login_required
def get_entry_full(entry_id):
    entries = data_service.get_records('Health_Entries')
    entry = next((e for e in entries if e['id'] == entry_id), None)
    if not entry:
        return jsonify({'error': 'Not found'}), 404
        
    atts = [a for a in data_service.get_records('Health_Attachments') if a.get('entry_id') == entry_id]
    meds = [m for m in data_service.get_records('Health_Medicines') if m.get('entry_id') == entry_id]
    
    return jsonify({
        'entry': entry,
        'attachments': atts,
        'medicines': meds
    })

# ---------------------------------------------------------
# API ROUTES: ATTACHMENTS
# ---------------------------------------------------------

@app.route('/api/attachments', methods=['GET'])
@login_required
def get_attachments():
    return jsonify(data_service.get_records('Health_Attachments'))

# ---------------------------------------------------------
# API ROUTES: MEDICINES
# ---------------------------------------------------------

@app.route('/api/medicines', methods=['GET'])
@login_required
def get_medicines():
    return jsonify(data_service.get_records('Health_Medicines'))

@app.route('/api/medicines', methods=['POST'])
@login_required
def create_medicine():
    data = request.get_json(silent=True) or request.form.to_dict()
    data_service.create_record('Health_Medicines', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/medicines/<medicine_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_medicine(medicine_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        data_service.update_record('Health_Medicines', medicine_id, data)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('Health_Medicines', medicine_id)
        return jsonify({'success': True})

# ---------------------------------------------------------
# API ROUTES: MEASUREMENTS (blood pressure, glucose, weight...)
# ---------------------------------------------------------

def measurement_error(data):
    for field in ('person_id', 'metric'):
        if not str(data.get(field) or '').strip():
            return f'{field} is required'
    try:
        datetime.strptime(str(data.get('measured_at') or ''), '%Y-%m-%dT%H:%M')
    except ValueError:
        return 'Date and time are required'
    for field in ('value', 'value2'):
        raw = data.get(field)
        if field == 'value2' and raw in (None, ''):
            continue
        try:
            if not math.isfinite(float(raw)):
                raise ValueError
        except (TypeError, ValueError):
            return 'The reading must be a number'
    return None

@app.route('/api/measurements', methods=['GET', 'POST'])
@login_required
def measurements():
    data_service.ensure_table('Health_Measurements', TABLES['Health_Measurements'])
    if request.method == 'GET':
        return jsonify(data_service.get_records('Health_Measurements'))
    data = request.get_json(silent=True) or {}
    error = measurement_error(data)
    if error:
        return jsonify({'error': error}), 400
    data_service.create_record('Health_Measurements', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/measurements/<measurement_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_measurement(measurement_id):
    data_service.ensure_table('Health_Measurements', TABLES['Health_Measurements'])
    if request.method == 'DELETE':
        data_service.delete_record('Health_Measurements', measurement_id)
        return jsonify({'success': True})
    data = request.get_json(silent=True) or {}
    error = measurement_error(data)
    if error:
        return jsonify({'error': error}), 400
    data_service.update_record('Health_Measurements', measurement_id, data)
    return jsonify({'success': True})

# ---------------------------------------------------------
# API ROUTES: INSURANCE
# ---------------------------------------------------------

@app.route('/api/insurance', methods=['GET'])
@login_required
def get_insurance():
    return jsonify(data_service.get_records('Health_Insurance'))

@app.route('/api/insurance', methods=['POST'])
@login_required
def create_insurance():
    data = request.get_json(silent=True) or request.form.to_dict()
    existing = data.pop('existing_file_links', '')
    paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'insurance', 'data': data})
    all_paths = [p for p in existing.split(',') if p] + paths
    data['file_paths'] = ",".join(all_paths)
    data['file_drive_links'] = ",".join(all_paths)
    data_service.create_record('Health_Insurance', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/insurance/<insurance_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_insurance(insurance_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        has_existing = 'existing_file_links' in data
        existing = data.pop('existing_file_links', '')
        paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'insurance', 'data': data})
        if has_existing or paths:
            all_paths = [p for p in existing.split(',') if p] + paths
            data['file_paths'] = ",".join(all_paths)
            data['file_drive_links'] = ",".join(all_paths)
        data_service.update_record('Health_Insurance', insurance_id, data)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('Health_Insurance', insurance_id)
        return jsonify({'success': True})

# ---------------------------------------------------------
# API ROUTES: VAULT
# ---------------------------------------------------------

@app.route('/api/vault', methods=['GET'])
@login_required
def get_vault():
    return jsonify(data_service.get_records('Vault_Documents'))

@app.route('/api/vault', methods=['POST'])
@login_required
def create_vault_doc():
    data = request.get_json(silent=True) or request.form.to_dict()
    existing = data.pop('existing_file_links', '')
    paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'vault', 'data': data})
    all_paths = [p for p in existing.split(',') if p] + paths
    data['file_paths'] = ",".join(all_paths)
    data['file_drive_links'] = ",".join(all_paths)
    data_service.create_record('Vault_Documents', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/vault/<vault_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_vault_doc(vault_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        has_existing = 'existing_file_links' in data
        existing = data.pop('existing_file_links', '')
        paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'vault', 'data': data})
        if has_existing or paths:
            all_paths = [p for p in existing.split(',') if p] + paths
            data['file_paths'] = ",".join(all_paths)
            data['file_drive_links'] = ",".join(all_paths)
        data_service.update_record('Vault_Documents', vault_id, data)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('Vault_Documents', vault_id)
        return jsonify({'success': True})

# ---------------------------------------------------------
# API ROUTES: WARRANTY CARDS
# ---------------------------------------------------------

@app.route('/api/warranty', methods=['GET'])
@login_required
def get_warranty():
    return jsonify(data_service.get_records('Warranty_Cards'))

@app.route('/api/warranty', methods=['POST'])
@login_required
def create_warranty():
    data = request.get_json(silent=True) or request.form.to_dict()
    existing = data.pop('existing_file_links', '')
    paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'warranty', 'data': data})
    all_paths = [p for p in existing.split(',') if p] + paths
    data['file_paths'] = ",".join(all_paths)
    data['file_drive_links'] = ",".join(all_paths)
    data_service.create_record('Warranty_Cards', data)
    return jsonify({'success': True, 'id': data.get('id')})

@app.route('/api/warranty/<warranty_id>', methods=['PUT', 'DELETE'])
@login_required
def modify_warranty(warranty_id):
    if request.method == 'PUT':
        data = request.get_json(silent=True) or request.form.to_dict()
        has_existing = 'existing_file_links' in data
        existing = data.pop('existing_file_links', '')
        paths = data_service.handle_files(request.files, 'files', upload_context={'type': 'warranty', 'data': data})
        if has_existing or paths:
            all_paths = [p for p in existing.split(',') if p] + paths
            data['file_paths'] = ",".join(all_paths)
            data['file_drive_links'] = ",".join(all_paths)
        data_service.update_record('Warranty_Cards', warranty_id, data)
        return jsonify({'success': True})
    elif request.method == 'DELETE':
        data_service.delete_record('Warranty_Cards', warranty_id)
        return jsonify({'success': True})

if __name__ == '__main__':
    # The Werkzeug debugger can execute code, so never expose it by default
    debug = os.environ.get('FLASK_DEBUG') == '1'
    app.run(host='127.0.0.1' if debug else '0.0.0.0', port=5001, debug=debug)
