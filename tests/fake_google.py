"""In-memory stand-ins for the Sheets and Drive clients.

They sit underneath the real DataService, so its row/column logic is exercised
unmodified without credentials or network access.
"""
import re
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class _Call:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, **_kwargs):
        return self.fn()


class FakeSheets:
    def __init__(self, tables):
        self.tabs = {name: [list(cols)] for name, cols in tables.items()}
        self.fail_reads = False

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId=None, range=None, fields=None):
        def run():
            if self.fail_reads:
                raise RuntimeError('sheets unavailable')
            if range is None:
                return {'sheets': [{'properties': {'title': t}} for t in self.tabs]}
            tab, cells = range.split('!')
            rows = [list(r) for r in self.tabs[tab]]
            if cells == '1:1':
                rows = rows[:1]
            # Like the real API: trailing empty cells are dropped
            for r in rows:
                while r and r[-1] == '':
                    r.pop()
            return {'values': rows} if rows else {}
        return _Call(run)

    def batchUpdate(self, spreadsheetId=None, body=None):
        return _Call(lambda: [self.tabs.setdefault(r['addSheet']['properties']['title'], []) for r in body['requests']])

    def append(self, spreadsheetId=None, range=None, body=None, **_kw):
        tab = range.split('!')[0]
        return _Call(lambda: self.tabs[tab].extend([str(c) for c in r] for r in body['values']))

    def update(self, spreadsheetId=None, range=None, body=None, **_kw):
        tab, cell = range.split('!')
        row = int(re.search(r'\d+', cell).group()) - 1
        def run():
            while len(self.tabs[tab]) <= row:
                self.tabs[tab].append([])
            self.tabs[tab][row] = [str(c) for c in body['values'][0]]
        return _Call(run)


class FakeDrive:
    def __init__(self):
        self.items = {}
        self.fail_uploads = False

    def files(self):
        return self

    def list(self, q='', **_kw):
        name = re.search(r"name='(.*?)' and", q).group(1)
        parent = re.search(r"and '(.*?)' in parents", q).group(1)
        return _Call(lambda: {'files': [
            {'id': i, 'name': f['name']} for i, f in self.items.items()
            if f['name'] == name and parent in f['parents'] and f['data'] is None]})

    def create(self, body=None, media_body=None, **_kw):
        def run():
            if media_body is not None and self.fail_uploads:
                raise RuntimeError('drive unavailable')
            fid = f'file{len(self.items) + 1}'
            data = media_body.getbytes(0, media_body.size()) if media_body is not None else None
            self.items[fid] = {'name': body['name'], 'parents': body['parents'], 'data': data,
                               'mimeType': media_body.mimetype() if media_body is not None else body['mimeType']}
            return {'id': fid, 'webViewLink': f'https://drive.google.com/file/d/{fid}/view'}
        return _Call(run)

    def get(self, fileId=None, **_kw):
        return _Call(lambda: {k: self.items[fileId][k] for k in ('name', 'mimeType')})

    def get_media(self, fileId=None):
        return _Call(lambda: self.items[fileId]['data'])


def load_app():
    """Import app.py with Google stubbed out; returns (module, sheets, drive)."""
    import os
    os.environ.update(READ_PIN='1357', WRITE_PIN='2468', SPREADSHEET_ID='sheet', DRIVE_ROOT_FOLDER_ID='root')
    from init_gsheets import TABLES
    from services import google_svc
    sheets, drive = FakeSheets(TABLES), FakeDrive()
    for name in ('app',):
        sys.modules.pop(name, None)
    with mock.patch.object(google_svc.DataService, '_get_credentials', return_value=object()), \
            mock.patch.object(google_svc, 'build', side_effect=lambda api, *_a, **_k: sheets if api == 'sheets' else drive):
        import app
    app.app.testing = False
    app.app.config['PROPAGATE_EXCEPTIONS'] = False
    return app, sheets, drive
