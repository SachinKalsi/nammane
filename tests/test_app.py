import io
import json
import unittest
from unittest import mock

from tests.fake_google import load_app

WRITE = {'X-Access-Pin': '2468'}
READ = {'X-Access-Pin': '1357'}


class Base(unittest.TestCase):
    def setUp(self):
        self.mod, self.sheets, self.drive = load_app()
        self.c = self.mod.app.test_client()

    def rows(self, path):
        return self.c.get(path, headers=WRITE).get_json()

    def make_entry(self, **extra):
        form = {'id': 'e1', 'person_id': 'p1', 'name': 'Checkup', 'date': '2026-01-01'}
        form.update(extra)
        return self.c.post('/api/entries', headers=WRITE, data=form, content_type='multipart/form-data')

    def with_attachment(self):
        self.make_entry(attachments=json.dumps([{'name': 'Blood report', 'file_index': 0}]),
                        att_file_0=(io.BytesIO(b'%PDF-1'), 'blood.pdf'))
        atts = self.rows('/api/attachments')
        self.assertEqual(len(atts), 1)
        return atts[0]


class Attachments(Base):
    def test_malformed_attachments_do_not_wipe_existing(self):
        self.with_attachment()
        self.c.put('/api/entries/e1', headers=WRITE, data={'name': 'x', 'attachments': '{oops'})
        self.assertEqual(len(self.rows('/api/attachments')), 1)

    def test_stale_client_does_not_delete_unseen_attachment(self):
        """Phone B edits a report it loaded before phone A added a file."""
        self.with_attachment()
        self.c.put('/api/entries/e1', headers=WRITE,
                   data={'name': 'x', 'attachments': '[]', 'removed_attachment_ids': '[]'})
        self.assertEqual(len(self.rows('/api/attachments')), 1)

    def test_explicit_removal_deletes(self):
        att = self.with_attachment()
        self.c.put('/api/entries/e1', headers=WRITE,
                   data={'attachments': '[]', 'removed_attachment_ids': json.dumps([att['id']])})
        self.assertEqual(self.rows('/api/attachments'), [])

    def test_edit_keeps_id_and_appends_file(self):
        att = self.with_attachment()
        self.c.put('/api/entries/e1', headers=WRITE, content_type='multipart/form-data', data={
            'removed_attachment_ids': '[]',
            'attachments': json.dumps([{'id': att['id'], 'name': 'Renamed', 'file_index': 3,
                                        'existing_file_link': att['file_drive_link']}]),
            'att_file_3': (io.BytesIO(b'%PDF-2'), 'more.pdf')})
        after = self.rows('/api/attachments')
        self.assertEqual([(a['id'], a['name']) for a in after], [(att['id'], 'Renamed')])
        self.assertEqual(len(after[0]['file_drive_link'].split(',')), 2)

    def test_delete_entry_deletes_attachments(self):
        self.with_attachment()
        self.c.delete('/api/entries/e1', headers=WRITE)
        self.assertEqual(self.rows('/api/attachments'), [])


class Saving(Base):
    def test_failed_upload_leaves_no_half_saved_report(self):
        self.drive.fail_uploads = True
        r = self.make_entry(attachments=json.dumps([{'name': 'a', 'file_index': 0}]),
                            att_file_0=(io.BytesIO(b'x'), 'a.pdf'))
        self.assertEqual(r.status_code, 502)
        self.assertIn('error', r.get_json())
        self.assertEqual(self.rows('/api/entries'), [])

    def test_retry_with_same_id_does_not_duplicate(self):
        for _ in range(2):
            self.c.post('/api/medicines', headers=WRITE, json={'id': 'm1', 'medicine_name': 'Metformin'})
        self.assertEqual(len(self.rows('/api/medicines')), 1)

    def test_retry_with_same_id_does_not_duplicate_attachments(self):
        for _ in range(2):
            self.make_entry(attachments=json.dumps([{'client_id': 'a1', 'name': 'BP', 'file_index': -1}]))
        self.assertEqual(len(self.rows('/api/attachments')), 1)

    def test_update_of_missing_or_deleted_record_is_404(self):
        self.assertEqual(self.c.put('/api/people/nope', headers=WRITE, json={'name': 'x'}).status_code, 404)
        self.c.post('/api/people', headers=WRITE, json={'id': 'p1', 'name': 'A'})
        self.c.delete('/api/people/p1', headers=WRITE)
        self.assertEqual(self.c.put('/api/people/p1', headers=WRITE, json={'name': 'x'}).status_code, 404)

    def test_update_cannot_change_id(self):
        self.c.post('/api/people', headers=WRITE, json={'id': 'p1', 'name': 'A'})
        self.c.put('/api/people/p1', headers=WRITE, json={'id': 'evil', 'name': 'B'})
        self.assertEqual([(p['id'], p['name']) for p in self.rows('/api/people')], [('p1', 'B')])

    def test_google_failure_is_json_error(self):
        self.sheets.fail_reads = True
        r = self.c.get('/api/people', headers=WRITE)
        self.assertEqual(r.status_code, 502)
        self.assertTrue(r.is_json)

    def test_file_modules_round_trip(self):
        for path, name in (('insurance', 'provider'), ('vault', 'name'), ('warranty', 'product')):
            with self.subTest(path):
                self.c.post(f'/api/{path}', headers=WRITE, content_type='multipart/form-data',
                            data={'id': 'x', name: 'A', 'files': (io.BytesIO(b'1'), '1.pdf')})
                old = self.rows(f'/api/{path}')[0]['file_drive_links']
                self.c.put(f'/api/{path}/x', headers=WRITE, content_type='multipart/form-data',
                           data={name: 'B', 'existing_file_links': old, 'files': (io.BytesIO(b'2'), '2.pdf')})
                rec = self.rows(f'/api/{path}')[0]
                self.assertEqual(rec[name], 'B')
                self.assertEqual(len(rec['file_drive_links'].split(',')), 2)
                self.c.put(f'/api/{path}/x', headers=WRITE, data={'existing_file_links': ''})
                self.assertEqual(self.rows(f'/api/{path}')[0]['file_drive_links'], '')


class Measurements(Base):
    BP = {'id': 'b1', 'person_id': 'p1', 'metric': 'Blood Pressure', 'measured_at': '2026-12-01T08:30',
          'value': '128', 'value2': '84', 'unit': 'mmHg'}

    def post(self, **changes):
        return self.c.post('/api/measurements', headers=WRITE, json={**self.BP, **changes})

    def test_missing_tab_is_created_on_an_existing_install(self):
        del self.sheets.tabs['Health_Measurements']
        self.assertEqual(self.rows('/api/measurements'), [])
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.rows('/api/measurements')[0]['value2'], '84')

    def test_existing_tab_headers_are_never_rewritten(self):
        self.sheets.tabs['Health_Measurements'] = [['id', 'value', 'metric', 'extra'], ['z', '5', 'Weight', 'keep']]
        self.rows('/api/measurements')
        self.assertEqual(self.sheets.tabs['Health_Measurements'][0], ['id', 'value', 'metric', 'extra'])

    def test_edit_and_delete(self):
        self.post()
        r = self.c.put('/api/measurements/b1', headers=WRITE, json={**self.BP, 'value': '119.5'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.rows('/api/measurements')[0]['value'], '119.5')
        self.c.delete('/api/measurements/b1', headers=WRITE)
        self.assertEqual(self.rows('/api/measurements'), [])

    def test_bad_readings_are_rejected(self):
        for bad in ({'value': 'abc'}, {'value': ''}, {'value': 'nan'}, {'value2': 'x'}, {'person_id': ''},
                    {'metric': ' '}, {'measured_at': ''}, {'measured_at': '01/12/2026'}):
            with self.subTest(bad):
                self.assertEqual(self.post(**bad).status_code, 400)
        self.assertEqual(self.rows('/api/measurements'), [])

    def test_read_only_pin_can_view_but_not_add(self):
        self.assertEqual(self.c.get('/api/measurements', headers=READ).status_code, 200)
        self.assertEqual(self.c.post('/api/measurements', headers=READ, json=self.BP).status_code, 403)


class Auth(Base):
    def login(self, pin):
        return self.c.post('/api/login', json={'pin': pin})

    def test_roles(self):
        self.assertEqual(self.login('2468').get_json()['role'], 'write')
        self.assertEqual(self.login('1357').get_json()['role'], 'read')
        self.assertEqual(self.c.post('/api/people', headers=READ, json={'name': 'x'}).status_code, 403)

    def test_five_different_guesses_lock_out(self):
        for i in range(5):
            self.assertEqual(self.login(f'000{i}').status_code, 401)
        self.assertEqual(self.login('2468').status_code, 429)

    def test_open_tab_with_old_pin_does_not_lock_out_household(self):
        """After a PIN change, an open tab fires 7 parallel loads with the old PIN."""
        for _ in range(7):
            self.c.get('/api/people', headers={'X-Access-Pin': '9999'})
        self.assertEqual(self.login('2468').status_code, 200)

    def test_missing_pin_is_not_a_guess(self):
        for _ in range(7):
            self.assertEqual(self.c.get('/api/people').status_code, 401)
        self.assertEqual(self.login('2468').status_code, 200)

    def test_file_links_do_not_need_the_pin(self):
        """?pin= put the write PIN in browser history, server logs and shared links."""
        self.c.post('/api/vault', headers=WRITE, content_type='multipart/form-data',
                    data={'id': 'v', 'name': 'PAN', 'files': (io.BytesIO(b'%PDF'), 'pan.pdf')})
        link = self.rows('/api/vault')[0]['file_drive_links']
        token = self.login('1357').get_json().get('file_token')
        self.assertTrue(token)
        self.assertNotIn('1357', token)
        ok = self.c.get('/api/drive/proxy', query_string={'link': link, 'token': token, 'name': 'PAN'})
        self.assertEqual((ok.status_code, ok.data), (200, b'%PDF'))
        self.assertTrue(ok.headers['Content-Disposition'].startswith('inline'))
        self.assertIn('PAN.pdf', ok.headers['Content-Disposition'])
        saved = self.c.get('/api/drive/proxy', query_string={'link': link, 'token': token, 'name': 'PAN', 'download': '1'})
        self.assertTrue(saved.headers['Content-Disposition'].startswith('attachment'))
        self.assertEqual(self.c.get('/api/drive/proxy', query_string={'link': link, 'token': 'bad'}).status_code, 401)
        self.assertEqual(self.c.get('/api/drive/proxy', query_string={'link': link, 'pin': '1357'}).status_code, 401)
        with mock.patch.object(self.mod, 'WRITE_PIN', '7777'):
            self.assertEqual(self.c.get('/api/drive/proxy', query_string={'link': link, 'token': token}).status_code, 401)

    def test_uploaded_html_is_never_rendered_inline(self):
        self.c.post('/api/vault', headers=WRITE, content_type='multipart/form-data',
                    data={'id': 'v', 'name': 'x', 'files': (io.BytesIO(b'<script>'), 'x.html', 'text/html')})
        link = self.rows('/api/vault')[0]['file_drive_links']
        token = self.login('2468').get_json().get('file_token')
        r = self.c.get('/api/drive/proxy', query_string={'link': link, 'token': token, 'pin': '2468'})
        self.assertTrue(r.headers['Content-Disposition'].startswith('attachment'))


class InitSheets(unittest.TestCase):
    def test_header_read_failure_never_rewrites_headers(self):
        """A transient read error used to overwrite row 1 with the default column order."""
        import init_gsheets
        service = mock.MagicMock()
        service.spreadsheets().get().execute.return_value = {'sheets': [
            {'properties': {'title': t, 'sheetId': 1}} for t in init_gsheets.TABLES]}
        service.spreadsheets().values().get().execute.side_effect = RuntimeError('quota')
        with mock.patch.dict('os.environ', SPREADSHEET_ID='s'), \
                mock.patch('os.path.exists', return_value=True), \
                mock.patch.object(init_gsheets, 'Credentials'), \
                mock.patch.object(init_gsheets, 'build', return_value=service):
            try:
                init_gsheets.main()
            except RuntimeError:
                pass
        service.spreadsheets().values().update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
