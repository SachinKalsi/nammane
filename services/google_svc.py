import os
import io
import json
import uuid
import threading
from datetime import datetime
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

SCOPES = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']

# Retries (with backoff) for rate limits, 5xx and connections that went stale
RETRIES = 3

class RecordNotFound(Exception):
    pass

class DataService:
    def __init__(self):
        self.spreadsheet_id = os.environ.get('SPREADSHEET_ID')
        self.drive_folder_id = os.environ.get('DRIVE_ROOT_FOLDER_ID')
        
        self.credentials = self._get_credentials()
                
        self.sheets_service = build('sheets', 'v4', credentials=self.credentials) if self.credentials else None
        self.drive_service = build('drive', 'v3', credentials=self.credentials) if self.credentials else None
        # Reentrant: a read-then-write must hold it throughout
        self.lock = threading.RLock()
        self._ready_tables = set()

    def _get_credentials(self):
        creds = None
        # The file token.json stores the user's access and refresh tokens
        if os.path.exists('token.json'):
            creds = Credentials.from_authorized_user_file('token.json', SCOPES)
            
        # If there are no (valid) credentials available, let the user log in.
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                flow = InstalledAppFlow.from_client_secrets_file('credentials.json', SCOPES)
                creds = flow.run_local_server(port=0)
            # Save the credentials for the next run
            with open('token.json', 'w') as token:
                token.write(creds.to_json())
        return creds

    def ensure_table(self, sheet_name, columns):
        """Create a tab added in a later version, so upgrading needs no manual step."""
        if not self.sheets_service or sheet_name in self._ready_tables:
            return
        with self.lock:
            api = self.sheets_service.spreadsheets()

            def exists():
                meta = api.get(spreadsheetId=self.spreadsheet_id, fields='sheets.properties.title').execute(num_retries=RETRIES)
                return any(s['properties']['title'] == sheet_name for s in meta.get('sheets', []))

            if not exists():
                try:
                    api.batchUpdate(spreadsheetId=self.spreadsheet_id, body={
                        'requests': [{'addSheet': {'properties': {'title': sheet_name}}}]}).execute()
                except Exception:
                    if not exists():  # otherwise another worker just created it
                        raise
            # Only ever write headers to an empty tab
            if not self._read_rows(sheet_name):
                api.values().update(
                    spreadsheetId=self.spreadsheet_id,
                    range=f"{sheet_name}!A1",
                    valueInputOption="RAW",
                    body={"values": [columns]}
                ).execute(num_retries=RETRIES)
            self._ready_tables.add(sheet_name)

    def _read_rows(self, sheet_name):
        with self.lock:
            res = self.sheets_service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A:Z"
            ).execute(num_retries=RETRIES)
        return res.get('values', [])

    @staticmethod
    def _find_row(values, record_id):
        """Return (row index, is_deleted) for an id, or (None, False)."""
        headers = values[0] if values else []
        if 'id' not in headers:
            return None, False
        id_col = headers.index('id')
        del_col = headers.index('is_deleted') if 'is_deleted' in headers else None
        for i, row in enumerate(values[1:], start=1):
            if len(row) > id_col and row[id_col] == record_id:
                deleted = del_col is not None and len(row) > del_col and str(row[del_col]).upper() == 'TRUE'
                return i, deleted
        return None, False

    def get_records(self, sheet_name):
        if not self.sheets_service:
            return []
        
        values = self._read_rows(sheet_name)
        if not values or len(values) < 2:
            return []
            
        headers = values[0]
        records = []
        for row in values[1:]:
            record = {}
            for i, header in enumerate(headers):
                record[header] = row[i] if i < len(row) else ''
            
            # Skip soft-deleted records
            if str(record.get('is_deleted', '')).upper() == 'TRUE':
                continue
                
            records.append(record)
        return records

    def create_record(self, sheet_name, data):
        if not self.sheets_service:
            return None
            
        if 'id' not in data or not data['id']:
            data['id'] = str(uuid.uuid4())
        data['created_at'] = datetime.utcnow().isoformat()

        with self.lock:
            values = self._read_rows(sheet_name)
            if not values:
                raise RuntimeError(f'Sheet {sheet_name} has no header row; run init_gsheets.py')
            # A retry after a dropped connection carries the same id: update, don't duplicate
            row_idx, _deleted = self._find_row(values, data['id'])
            if row_idx is not None:
                self.update_record(sheet_name, data['id'], data)
                return data['id']

            row = ['' if data.get(h) is None else data.get(h) for h in values[0]]
            # No num_retries here: appending is not idempotent
            self.sheets_service.spreadsheets().values().append(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A:A",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row]}
            ).execute()
        return data['id']

    def update_record(self, sheet_name, record_id, data):
        if not self.sheets_service:
            return
        data = {k: v for k, v in data.items() if k not in ('id', 'created_at')}

        # Hold the lock across read and write so concurrent edits can't undo each other
        with self.lock:
            values = self._read_rows(sheet_name)
            row_idx, deleted = self._find_row(values, record_id)
            if row_idx is None or deleted:
                raise RecordNotFound(record_id)

            current_row = values[row_idx]
            new_row = []
            for i, h in enumerate(values[0]):
                if h in data:
                    new_row.append('' if data[h] is None else data[h])
                else:
                    new_row.append(current_row[i] if i < len(current_row) else '')

            self.sheets_service.spreadsheets().values().update(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A{row_idx + 1}",
                valueInputOption="RAW",
                body={"values": [new_row]}
            ).execute(num_retries=RETRIES)

    def _get_or_create_folder(self, folder_name, parent_id):
        if not self.drive_service or not folder_name: return parent_id
        safe_name = folder_name.replace("'", "\\'")
        query = f"name='{safe_name}' and '{parent_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
        with self.lock:
            res = self.drive_service.files().list(q=query, spaces='drive', fields='files(id, name)').execute(num_retries=RETRIES)
            files = res.get('files', [])
            if files:
                return files[0]['id']
            file_metadata = {'name': folder_name, 'mimeType': 'application/vnd.google-apps.folder', 'parents': [parent_id]}
            folder = self.drive_service.files().create(body=file_metadata, fields='id').execute()
            return folder.get('id')

    @staticmethod
    def _sanitize_folder_name(name, default='Other'):
        cleaned = "".join(c for c in str(name or '') if c.isalnum() or c in " _-").strip()
        return cleaned or default

    def _ensure_drive_path(self, path_parts):
        current = self.drive_folder_id
        for part in path_parts:
            if part and str(part).strip():
                current = self._get_or_create_folder(str(part).strip(), current)
        return current

    def delete_record(self, sheet_name, record_id):
        try:
            self.update_record(sheet_name, record_id, {'is_deleted': 'TRUE'})
        except RecordNotFound:
            pass  # already gone, e.g. deleted on another device

    def handle_files(self, req_files, key_prefix='files', upload_context=None):
        paths = []
        if not self.drive_service:
            return paths
        
        target_folder = self.drive_folder_id
        if upload_context:
            t = upload_context.get('type')
            d = upload_context.get('data', {})
            if t == 'insurance':
                pn = d.get('policy_name', 'UnknownPolicy')
                prov = d.get('provider', 'UnknownProvider')
                f_name = self._sanitize_folder_name(f"{prov}_{pn}", 'InsurancePolicy')
                target_folder = self._ensure_drive_path(['Insurance', f_name])
            elif t == 'vault':
                cat = self._sanitize_folder_name(d.get('category') or 'Personal', 'Personal')
                pid = (d.get('person_id') or '').strip()
                person_name = 'Family'
                if pid:
                    person = next((p for p in self.get_records('People') if p.get('id') == pid), None)
                    if person and person.get('name'):
                        person_name = person['name']
                person_name = self._sanitize_folder_name(person_name, 'Family')
                target_folder = self._ensure_drive_path(['DocumentsVault', cat, person_name])
            elif t == 'warranty':
                prod = self._sanitize_folder_name(d.get('product') or 'Product', 'Product')
                target_folder = self._ensure_drive_path(['WarrantyCards', prod])
                
        if key_prefix == 'files':
            for f in req_files.getlist(key_prefix):
                if f and f.filename:
                    file_metadata = {
                        'name': f.filename,
                        'parents': [target_folder]
                    }
                    media = MediaIoBaseUpload(io.BytesIO(f.read()), mimetype=f.mimetype or 'application/octet-stream', resumable=True)
                    with self.lock:
                        file = self.drive_service.files().create(body=file_metadata, media_body=media, fields='id, webViewLink').execute(num_retries=RETRIES)
                    if file.get('webViewLink'):
                        paths.append(file['webViewLink'])
        return paths

    def upload_entry_files(self, entry, req):
        """Upload att_file_<i> files for a report. Returns {i: [drive links]}."""
        saved_files = {}
        has_files = any(f and f.filename for k in req.files for f in req.files.getlist(k) if k.startswith('att_file_'))
        if self.drive_service and has_files:
            person_id = entry.get('person_id')
            person = next((p for p in self.get_records('People') if p.get('id') == person_id), None)
            person_name = self._sanitize_folder_name(person.get('name') if person else '', 'Unknown')
            entry_name = entry.get('name') or 'Entry'
            date = entry.get('date') or ''
            folder_name = self._sanitize_folder_name(f"{entry_name}_{date}" if date else entry_name, 'Entry')
            target_folder = self._ensure_drive_path(['MedicalReports', person_name, folder_name])

            for key in req.files.keys():
                if key.startswith('att_file_'):
                    try:
                        idx = int(key.split('_')[-1])
                    except ValueError:
                        continue
                    saved_files.setdefault(idx, [])
                    for file_obj in req.files.getlist(key):
                        if file_obj and file_obj.filename:
                            file_metadata = {
                                'name': file_obj.filename,
                                'parents': [target_folder]
                            }
                            media = MediaIoBaseUpload(io.BytesIO(file_obj.read()), mimetype=file_obj.mimetype or 'application/octet-stream', resumable=True)
                            with self.lock:
                                file = self.drive_service.files().create(body=file_metadata, media_body=media, fields='webViewLink').execute(num_retries=RETRIES)
                            if file.get('webViewLink'):
                                saved_files[idx].append(file.get('webViewLink'))
        return saved_files

    def process_entry_attachments(self, entry_id, req, saved_files):
        if not self.sheets_service:
            return
        if 'attachments' not in req.form and not saved_files:
            return

        def json_list(field):
            try:
                value = json.loads(req.form.get(field) or '[]')
            except ValueError:
                return []
            return value if isinstance(value, list) else []

        atts = [a for a in json_list('attachments') if isinstance(a, dict)]
        existing_atts = [a for a in self.get_records('Health_Attachments') if a.get('entry_id') == entry_id]
        existing_by_id = {a.get('id'): a for a in existing_atts if a.get('id')}
        matched_indices = set()

        for att_num, att in enumerate(atts, start=1):
            idx = att.get('file_index', -1)
            if idx in saved_files:
                matched_indices.add(idx)
            ext_link = att.get('existing_file_link') or ''
            new_links = saved_files.get(idx, [])
            all_links = [p for p in ext_link.split(',') if p] + [p for p in new_links if p]
            new_path = ",".join(all_links)
            # client_id lets a retried save find the row it already created. An id that
            # was deleted on another device is saved as a new row rather than dropped.
            att_id = att.get('id') if att.get('id') in existing_by_id else att.get('client_id') or str(uuid.uuid4())
            att_name = (att.get('name') or '').strip() or f"Attachment {att_num}"
            att_data = {
                'id': att_id,
                'entry_id': entry_id,
                'name': att_name,
                'value': att.get('value') or '',
                'datetime': att.get('datetime') or '',
                'description': att.get('description') or '',
                'file_path': new_path,
                'file_drive_link': new_path
            }
            if att_id in existing_by_id:
                self.update_record('Health_Attachments', att_id, att_data)
            else:
                self.create_record('Health_Attachments', att_data)

        # Ensure any uploaded att_file_<i> without a matching entry in `atts` is never silently lost
        for idx, links in sorted(saved_files.items()):
            if idx not in matched_indices and links:
                att_id = str(uuid.uuid4())
                new_path = ",".join(links)
                self.create_record('Health_Attachments', {
                    'id': att_id,
                    'entry_id': entry_id,
                    'name': f"Attachment {idx + 1}",
                    'value': '',
                    'datetime': '',
                    'description': '',
                    'file_path': new_path,
                    'file_drive_link': new_path
                })

        # Delete only what the user explicitly removed. Inferring it from what is
        # missing would wipe files added on another device since this form loaded.
        for att_id in json_list('removed_attachment_ids'):
            if att_id in existing_by_id:
                self.delete_record('Health_Attachments', att_id)

    def stream_file(self, web_view_link):
        if not self.drive_service or not web_view_link:
            return None, None, None
            
        # extract file_id from link like https://drive.google.com/file/d/xxxx/view
        try:
            file_id = web_view_link.split('/d/')[1].split('/')[0]
        except IndexError:
            return None, None, None
            
        with self.lock:
            try:
                # Get the file metadata to find its mimeType and name
                meta = self.drive_service.files().get(fileId=file_id, fields='mimeType,name').execute(num_retries=RETRIES)
                mime = meta.get('mimeType', 'application/octet-stream')
                name = meta.get('name') or ''
                
                # Fetch raw bytes
                data = self.drive_service.files().get_media(fileId=file_id).execute(num_retries=RETRIES)
                return data, mime, name
            except Exception as e:
                print(f"Failed to stream proxy file: {e}")
                return None, None, None
