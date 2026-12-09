import http.client
import io
import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import repo_cleaner as app


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        self.server, self.port = app.make_server(0)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, headers=None, body=None):
        client = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            client.request(method, path, body=body, headers=headers or {})
            reply = client.getresponse()
            return reply.status, reply.read()
        finally:
            client.close()

    def test_home_does_not_publish_session_secret(self):
        status, body = self.request('GET', '/')
        self.assertEqual(200, status)
        self.assertNotIn(app.TOKEN.encode(), body)

    def test_rejects_unexpected_host(self):
        status, _ = self.request('GET', '/', {'Host': 'example.invalid'})
        self.assertEqual(403, status)

    def test_requires_origin_on_posts_even_with_valid_session(self):
        status, _ = self.request('POST', '/api/nonexistent', {'X-Token': app.TOKEN}, '{}')
        self.assertEqual(403, status)

    def test_port_zero_reports_the_port_actually_bound(self):
        self.assertEqual(self.server.server_port, self.port)

    def test_second_launch_uses_a_different_port(self):
        second, port = app.make_server(self.port)
        self.addCleanup(second.server_close)
        self.assertNotEqual(self.port, port)

    def test_stale_session_gets_reopen_message(self):
        status, body = self.request('GET', '/api/status', {'X-Token': 'old-session'})
        self.assertEqual(403, status)
        self.assertIn('launch link', json.loads(body)['error'])

    def post(self, path, payload, token='fixture_a'):
        status, data = self.request('POST', path, {
            'Origin': f'http://127.0.0.1:{self.port}', 'X-Token': app.TOKEN,
            'Content-Type': 'application/json', 'X-GH-Token': token,
        }, json.dumps(payload))
        return status, json.loads(data)

    def test_actions_are_bound_to_loaded_target_and_credential(self):
        rows = [{'id': 'R1', 'nameWithOwner': 'original/demo'},
                {'id': 'R2', 'nameWithOwner': 'different/demo'}]
        with patch.object(app, 'resolve_token', side_effect=lambda t: t), patch.object(
            app, 'list_repos', return_value=rows
        ), patch.object(app, 'do_action', return_value=(True, 'fixture')) as action:
            status, data = self.post('/api/repos', {'username': 'original'})
            self.assertEqual(200, status)
            self.assertEqual(rows[:1], data['repos'])
            payload = {'context': data['context'], 'repo_id': 'R1', 'action': 'archive',
                       'backup_dir': '.', 'username': 'different'}
            self.assertEqual(400, self.post('/api/action', payload, 'fixture_b')[0])
            self.assertEqual(400, self.post('/api/action', dict(payload, repo_id='R2'))[0])
            action.assert_not_called()
            self.assertEqual(200, self.post('/api/action', payload)[0])
            self.assertEqual('original/demo', action.call_args.args[0])


class BackupSafetyTests(unittest.TestCase):
    def test_existing_path_does_not_count_as_a_backup(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'demo.git').mkdir()
            with patch.object(app.shutil, 'which', return_value='git'), patch.object(
                app, 'run', return_value=(False, 'Clone failed')
            ):
                self.assertFalse(app.backup('example-owner', 'demo', root)[0])

    @unittest.skipUnless(shutil.which('git'), 'requires git')
    def test_fresh_mirror_with_real_git(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'source'
            source.mkdir()
            def git(*args):
                return subprocess.check_output(['git', '-C', str(source), *args],
                                               env=app.git_env(''), stderr=subprocess.PIPE, text=True).strip()

            git('init', '--initial-branch=main')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '--allow-empty', '-m', 'fixture')
            parent = Path(root) / 'owner-example-owner' / 'repo-demo'
            parent.mkdir(parents=True)
            (parent / 'old.git').mkdir()
            with patch.object(app, 'mirror_source', return_value=source.as_posix()), patch.object(
                app, 'export_github', return_value={'wiki': False}, create=True
            ), patch.object(app, 'fetch_lfs', return_value=0):
                ok, msg = app.backup('example-owner', 'demo', root)
                self.assertTrue(ok, msg)
                ok, msg = app.backup('example-owner', 'demo', root)
                self.assertTrue(ok, msg)
            manifests = list(parent.glob('*/manifest.json'))
            self.assertEqual(2, len(manifests))
            for manifest in manifests:
                self.assertTrue((manifest.parent / 'repo.git' / 'HEAD').is_file())
                self.assertEqual('example-owner/demo', json.loads(manifest.read_text())['repository'])
            self.assertEqual([], list(parent.glob('.staging-*')))

    def test_incomplete_export_does_not_publish_backup(self):
        with tempfile.TemporaryDirectory() as root, patch.object(
            app.shutil, 'which', return_value='git'
        ), patch.object(app, 'run', return_value=(True, '')), patch.object(
            app, 'verify_mirror', return_value=True
        ), patch.object(app, 'fetch_lfs', create=True), patch.object(
            app, 'export_github', side_effect=app.ClientError('Metadata unavailable'), create=True
        ):
            ok, message = app.backup('example-owner', 'demo', root)
            self.assertFalse(ok)
            self.assertIn('Metadata unavailable', message)
            self.assertEqual([], list(Path(root).glob('**/manifest.json')))

    def test_delete_fails_closed_on_backup_failure_or_identity_change(self):
        full = 'example-owner/demo'
        for identities, backup_result in [([True], (False, 'mirror failed')),
                                           ([True, False], (True, 'mirror created'))]:
            with self.subTest(identities=identities), patch.object(
                app, 'identity_matches', side_effect=identities
            ), patch.object(app, 'check_delete_access', return_value=''), patch.object(
                app, 'backup', return_value=backup_result
            ), patch.object(app, 'mutate_repo') as mutate:
                self.assertFalse(app.do_action(full, 'R1', 'delete', '.', full)[0])
                mutate.assert_not_called()

    def test_delete_requires_full_target(self):
        with patch.object(app, 'identity_matches') as identity:
            for confirm in ['', 'demo', 'other-owner/demo']:
                self.assertFalse(app.do_action('example-owner/demo', 'R1', 'delete', '.', confirm)[0])
            identity.assert_not_called()

    def test_missing_delete_scope_stops_before_backup(self):
        full = 'example-owner/demo'
        response = MagicMock()
        response.headers = {'X-OAuth-Scopes': 'gist, read:org, repo'}
        response.__enter__.return_value = response
        with patch.object(app, 'identity_matches', return_value=True), patch.object(
            app, 'github_get', return_value=response
        ), patch.object(app, 'backup') as backup, patch.object(app, 'mutate_repo') as mutate:
            ok, msg = app.do_action(full, 'R1', 'delete', '.', full)
            self.assertFalse(ok)
            self.assertIn('delete_repo', msg)
            backup.assert_not_called()
            mutate.assert_not_called()


class ExportTests(unittest.TestCase):
    def test_paginated_export_preserves_pr_discussions_and_release_files(self):
        def github_json(endpoint, token, label):
            base = '/repos/owner/demo'
            route, _, params = endpoint[len(base):].partition('?')
            fixtures = {
                '': {'full_name': 'owner/demo', 'has_wiki': False, 'has_issues': True},
                '/issues': [{'number': 2}, {'number': 3, 'pull_request': {}}],
                '/pulls': [{'number': 3}], '/issues/comments': [{'id': 4}],
                '/pulls/comments': [{'id': 5}], '/pulls/3/reviews': [{'id': 6}],
                '/releases': [{'id': 7}], '/releases/7/assets': [{'id': 8, 'name': 'demo.zip'}],
            }
            if route == '/issues' and 'page=2&' in params:
                return [{'number': 9}], ''
            return fixtures[route], '<unused>; rel="next"' if route == '/issues' else ''

        def save_asset(endpoint, token, asset, destination):
            destination.write_bytes(b'example')
            return hashlib.sha256(b'example').hexdigest()

        with tempfile.TemporaryDirectory() as root, patch.object(
            app, 'github_json', side_effect=github_json
        ), patch.object(app, 'release_asset', side_effect=save_asset):
            folder = Path(root)
            manifest = app.export_github('git', 'owner/demo', folder, 'fixture')
            self.assertEqual({'issues': 2, 'pull_requests': 1, 'releases': 1,
                              'conversation_comments': 1, 'review_comments': 1, 'release_assets': 1}, manifest['counts'])
            self.assertEqual({'3': [{'id': 6}]}, json.loads((folder / 'reviews.json').read_text()))
            asset = json.loads((folder / 'releases.json').read_text())[0]['assets'][0]
            self.assertEqual('demo.zip', asset['name'])
            self.assertEqual(b'example', (folder / asset['backup_file']).read_bytes())

    def test_release_asset_rejects_wrong_digest(self):
        with tempfile.TemporaryDirectory() as root, patch.object(app, 'github_get', return_value=io.BytesIO(b'bad')):
            with self.assertRaisesRegex(app.ClientError, 'checksum'):
                app.release_asset('/fixture', 'fixture', {'id': 1, 'size': 3, 'digest': 'sha256:' + '0' * 64},
                                  Path(root) / 'file.bin')

    def test_lfs_checks_object_content(self):
        payload = b'large file fixture'
        oid = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as root, patch.object(app, 'run', side_effect=[
            (True, f'{oid} - fixture.bin'), (True, ''), (True, f'{oid} - fixture.bin'), (True, ''),
        ]):
            folder = Path(root)
            path = folder / 'lfs' / 'objects' / oid[:2] / oid[2:4] / oid
            path.parent.mkdir(parents=True)
            path.write_bytes(payload)
            self.assertEqual(1, app.fetch_lfs('git', 'https://github.com/owner/demo.git', folder, 'fixture'))
            path.write_bytes(b'damaged')
            with self.assertRaisesRegex(app.ClientError, 'damaged'):
                app.fetch_lfs('git', 'https://github.com/owner/demo.git', folder, 'fixture')
