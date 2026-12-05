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

class DataService:
    def __init__(self):
        self.spreadsheet_id = os.environ.get('SPREADSHEET_ID')
        self.drive_folder_id = os.environ.get('DRIVE_ROOT_FOLDER_ID')
        
        self.credentials = self._get_credentials()
                
        self.sheets_service = build('sheets', 'v4', credentials=self.credentials) if self.credentials else None
        self.drive_service = build('drive', 'v3', credentials=self.credentials) if self.credentials else None
        self.lock = threading.Lock()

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

    # Helper function to get headers for mapping
    def _get_headers(self, sheet_name):
        with self.lock:
            res = self.sheets_service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!1:1"
            ).execute()
            return res.get('values', [[]])[0]

    def get_records(self, sheet_name):
        if not self.sheets_service:
            return []
        
        with self.lock:
            res = self.sheets_service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A:Z"
            ).execute()
        
        values = res.get('values', [])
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
        
        headers = self._get_headers(sheet_name)
        row = ['' if data.get(h) is None else data.get(h) for h in headers]
        
        with self.lock:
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
            
        with self.lock:
            res = self.sheets_service.spreadsheets().values().get(
                spreadsheetId=self.spreadsheet_id,
                range=f"{sheet_name}!A:Z"
            ).execute()
        
        values = res.get('values', [])
        if not values:
            return
            
        headers = values[0]
        id_index = headers.index('id') if 'id' in headers else 0
        
        row_idx = None
        for i, row in enumerate(values):
            if i > 0 and len(row) > id_index and row[id_index] == record_id:
                row_idx = i
                break
                
        if row_idx is not None:
            # Reconstruct the row
            current_row = values[row_idx]
            new_row = []
            for i, h in enumerate(headers):
                if h in data:
                    new_row.append('' if data[h] is None else data[h])
                elif i < len(current_row):
                    new_row.append(current_row[i])
                else:
                    new_row.append('')
                    
            range_to_update = f"{sheet_name}!A{row_idx + 1}"
            with self.lock:
                self.sheets_service.spreadsheets().values().update(
                    spreadsheetId=self.spreadsheet_id,
                    range=range_to_update,
                    valueInputOption="RAW",
                    body={"values": [new_row]}
                ).execute()

    def _get_or_create_folder(self, folder_name, parent_id):
        if not self.drive_service or not folder_name: return parent_id
        safe_name = folder_name.replace("'", "\\'")
        query = f"name='{safe_name}' and '{parent_id}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false"
        with self.lock:
            res = self.drive_service.files().list(q=query, spaces='drive', fields='files(id, name)').execute()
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
        self.update_record(sheet_name, record_id, {'is_deleted': 'TRUE'})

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
                        file = self.drive_service.files().create(body=file_metadata, media_body=media, fields='id, webViewLink').execute()
                    paths.append(file.get('webViewLink'))
        return paths

    def process_entry_attachments(self, entry_id, req):
        if not self.sheets_service: 
            return
        if 'attachments' not in req.form and not any(k.startswith('att_file_') for k in req.files.keys()):
            return
            
        atts_str = req.form.get('attachments', '[]')
        try:
            atts = json.loads(atts_str)
            if not isinstance(atts, list):
                atts = []
        except Exception:
            atts = []
            
        saved_files = {}
        if self.drive_service:
            target_folder = self.drive_folder_id
            
            # Find Person and Entry context
            entry = next((e for e in self.get_records('Health_Entries') if e.get('id') == entry_id), None)
            if entry:
                person_id = entry.get('person_id')
                person = next((p for p in self.get_records('People') if p.get('id') == person_id), None)
                person_name = person.get('name', 'Unknown') if person else 'Unknown'
                entry_name = entry.get('name', 'Entry')
                date = entry.get('date', '')
                folder_name = f"{entry_name}_{date}" if date else entry_name
                
                person_name = self._sanitize_folder_name(person_name, 'Unknown')
                folder_name = self._sanitize_folder_name(folder_name, 'Entry')
                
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
                                file = self.drive_service.files().create(body=file_metadata, media_body=media, fields='webViewLink').execute()
                            if file.get('webViewLink'):
                                saved_files[idx].append(file.get('webViewLink'))
                    
        existing_atts = [a for a in self.get_records('Health_Attachments') if a.get('entry_id') == entry_id]
        existing_by_id = {a.get('id'): a for a in existing_atts if a.get('id')}
        submitted_ids = set()
        matched_indices = set()

        for att_num, att in enumerate(atts, start=1):
            idx = att.get('file_index', -1)
            if idx in saved_files:
                matched_indices.add(idx)
            ext_link = att.get('existing_file_link', '')
            new_links = saved_files.get(idx, [])
            all_links = [p for p in ext_link.split(',') if p] + [p for p in new_links if p]
            new_path = ",".join(all_links)
            att_id = att.get('id') if att.get('id') in existing_by_id else str(uuid.uuid4())
            submitted_ids.add(att_id)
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
                submitted_ids.add(att_id)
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

        for ext in existing_atts:
            if ext.get('id') not in submitted_ids:
                self.delete_record('Health_Attachments', ext['id'])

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
                meta = self.drive_service.files().get(fileId=file_id, fields='mimeType,name').execute()
                mime = meta.get('mimeType', 'application/octet-stream')
                name = meta.get('name') or ''
                
                # Fetch raw bytes
                data = self.drive_service.files().get_media(fileId=file_id).execute()
                return data, mime, name
            except Exception as e:
                print(f"Failed to stream proxy file: {e}")
                return None, None, None
