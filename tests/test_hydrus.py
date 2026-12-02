import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import httpx
from PIL import Image
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from image_upgrader.batch import BatchControl, BatchOptions, BatchRunner
from image_upgrader.batch_store import BatchItemResult
from image_upgrader.core import fingerprint, inspect_picture
from image_upgrader.hydrus import HydrusClient, HydrusSettings, load_settings, local_endpoint, save_settings
from image_upgrader.hydrus_sync import HydrusBatchAdapter, SyncSession, SyncStore, sync_directory, sync_payload
from image_upgrader.saucenao import SearchOutcome
from image_upgrader.tags import Tag, TagResult

KEY = 'a' * 64
SERVICE = '6c6f63616c2074616773'
SETTINGS = HydrusSettings(service_key=SERVICE, service_name='my tags', auto_sync=True)
URL = 'https://www.pixiv.net/artworks/123'


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.threads = []
        self.fail = {}
        self.import_status = 1
        self.imported = set()
        self.permissions = [0, 1, 2]
        self.hook = None

    def __call__(self, request):
        self.calls.append(request)
        self.threads.append(threading.get_ident())
        path = request.url.path
        if self.hook:
            self.hook(request)
        if path in self.fail:
            return httpx.Response(self.fail[path], text='private error ' + KEY)
        if path == '/api_version':
            value = {'version': 90}
        elif path == '/verify_access_key':
            value = {'permits_everything': False, 'basic_permissions': self.permissions}
        elif path == '/get_services':
            value = {'services': {SERVICE: {'name': 'my tags', 'type': 5}, 'abcd': {'name': 'PTR', 'type': 0}}}
        elif path == '/add_files/add_file':
            data = json.loads(request.content)
            self.assert_snapshot(data)
            fp = fingerprint(Path(data['path']))
            value = {'status': 2 if fp in self.imported else self.import_status, 'hash': fp}
            if self.import_status in (1, 2):
                self.imported.add(fp)
        elif path in ('/add_tags/add_tags', '/add_urls/associate_url'):
            return httpx.Response(200)
        else:
            raise AssertionError('Unexpected API path ' + path)
        return httpx.Response(200, json=value)

    def assert_snapshot(self, data):
        assert data['delete_after_successful_import'] is False
        assert 'hydrus-staging' in data['path']
        assert Path(data['path']).is_file()

    def factory(self, settings, key):
        return HydrusClient(settings, key, transport=httpx.MockTransport(self))

    def count(self, endpoint):
        return sum(call.url.path == endpoint for call in self.calls)


class HydrusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        self.root = self.base / 'images'
        self.root.mkdir()
        Image.new('RGB', (64, 48), 'red').save(self.root / 'one.png')
        self.picture = inspect_picture(self.root / 'one.png')
        self.store = SyncStore(self.root)
        batch = self.store.create_batch(BatchOptions(), [self.picture])
        self.store.write_result(batch, BatchItemResult(self.picture, '无需替换', source_url=URL,
                                                     evidence=[{'matched': True}]))
        self.store.set_batch_status(batch, 'completed')
        self.api = FakeAPI()
        self.secret = patch('image_upgrader.hydrus_sync.access_key', return_value=KEY)
        self.secret.start()
        self.save_tags()

    def tearDown(self):
        self.secret.stop()
        self.store.close()
        self.temp.cleanup()

    def run_sync(self, **kwargs):
        return sync_directory(self.root, SETTINGS, [False], lambda _: None, client_factory=self.api.factory, **kwargs)

    def save_tags(self, names=('artist:test_artist', 'blue_hair')):
        from image_upgrader.tags import tag_from_text
        return self.store.write_tags(TagResult(self.picture, tags=[tag_from_text(name) for name in names], source_url=URL))

    def test_settings_defaults_and_local_address_validation(self):
        self.assertFalse(load_settings(self.base / 'profiles').auto_sync)
        for valid in ('http://127.0.0.1:45869/', 'http://localhost:45869', 'https://[::1]:45869'):
            self.assertFalse(local_endpoint(valid).endswith('/'))
        for invalid in ('http://example.com', 'http://192.168.1.2:45869', 'http://127.0.0.1/path',
                        'http://user:pass@localhost:45869', 'http://localhost:45869?key=private',
                        'file:///data', 'http://[', 'http://localhost:invalid'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                local_endpoint(invalid)

    def test_configuration_keeps_key_out_of_json_and_can_disable_without_key(self):
        profiles = self.base / 'profiles'
        with patch('image_upgrader.hydrus.keyring.set_password') as save:
            save_settings(profiles, SETTINGS, KEY)
            self.assertEqual(save.call_args.args[-1], KEY)
        self.assertNotIn(KEY, (self.base / 'hydrus.json').read_text())
        self.assertEqual(load_settings(profiles), SETTINGS)
        with patch('image_upgrader.hydrus.keyring.get_password', side_effect=AssertionError('unneeded read')):
            save_settings(profiles, replace(SETTINGS, auto_sync=False))
        self.assertFalse(load_settings(profiles).auto_sync)

    def test_permissions_and_local_tag_service_selection(self):
        client = self.api.factory(SETTINGS, KEY)
        try:
            self.assertEqual(client.test_connection()['services'][0]['service_key'], SERVICE)
            self.api.permissions = [1, 2]
            with self.assertRaisesRegex(ValueError, '权限'):
                client.test_connection()
            self.api.permissions = [0, 1, 2]
            other = self.api.factory(replace(SETTINGS, service_key='abcd'), KEY)
            try:
                with self.assertRaisesRegex(ValueError, '已不存在'):
                    other.verify_target()
            finally:
                other.close()
        finally:
            client.close()

    def test_sync_tags_urls_no_source_deletion_and_duplicate_content(self):
        self.save_tags()
        shutil.copyfile(self.picture.path, self.root / 'two.png')
        second = inspect_picture(self.root / 'two.png')
        self.store.write_tags(TagResult(second, tags=[Tag('test_artist', 'artist'), Tag('blue_hair')], source_url=URL))
        summary = self.run_sync()
        self.assertEqual(summary['counts'], {'已同步': 2})
        self.assertEqual(self.api.count('/add_files/add_file'), 1)
        self.assertEqual(self.api.count('/add_tags/add_tags'), 1)
        tag_call = next(call for call in self.api.calls if call.url.path == '/add_tags/add_tags')
        data = json.loads(tag_call.content)
        self.assertFalse(data['override_previously_deleted_mappings'])
        self.assertEqual(data['service_keys_to_tags'][SERVICE], ['artist:test_artist', 'blue_hair'])
        urls = next(call for call in self.api.calls if call.url.path == '/add_urls/associate_url')
        self.assertEqual(json.loads(urls.content)['urls_to_add'], [URL])
        self.assertTrue(self.picture.path.is_file())
        self.assertEqual(fingerprint(self.picture.path), self.picture.fingerprint)
        self.assertTrue(Path(summary['report']).is_file())
        self.assertEqual(list((self.root / '.image_upgrader_backups' / 'hydrus-staging').iterdir()), [])
        self.run_sync()
        self.assertEqual(self.api.count('/add_files/add_file'), 1)

    def test_partial_failure_retry_keeps_import_and_never_changes_image_or_tag_status(self):
        self.save_tags()
        self.api.fail['/add_tags/add_tags'] = 503
        self.assertEqual(self.run_sync()['counts'], {'失败': 1})
        self.assertEqual(self.store.result_for(self.picture).status, '无需替换')
        self.assertEqual(self.store.result(self.picture.path).status, '已保存')
        self.assertNotIn(KEY, self.store.job(SETTINGS.target, self.picture.path)['reason'])
        self.api.fail.clear()
        self.assertEqual(self.run_sync(failed_only=True)['counts'], {'已同步': 1})
        self.assertEqual(self.api.count('/add_files/add_file'), 1)
        self.assertEqual(self.api.count('/add_tags/add_tags'), 2)

    def test_previous_deletion_veto_bad_response_and_redirect_are_failures(self):
        for status in (3, 4, 7, 99):
            self.api.import_status = status
            self.assertEqual(self.run_sync(force=True)['counts'], {'失败': 1})
        for status in (301, 401, 403, 419, 429, 500):
            self.api.fail['/api_version'] = status
            summary = self.run_sync(force=True)
            self.assertEqual(summary['counts'], {'失败': 1})
            self.assertNotIn(KEY, Path(summary['report']).read_text(encoding='utf-8-sig'))
        self.assertTrue(self.picture.path.is_file())

    def test_file_and_txt_changes_are_rejected_without_resetting_work_progress(self):
        self.save_tags()
        txt = Path(str(self.picture.path) + '.txt')
        txt.write_text('changed externally', encoding='utf-8')
        self.assertEqual(self.run_sync()['counts'], {'失败': 1})
        self.assertEqual(self.api.calls, [])
        self.api.fail['/api_version'] = 503
        txt.write_text('artist:test_artist\nblue_hair\n', encoding='utf-8')
        self.run_sync()
        Image.new('RGB', (64, 48), 'blue').save(self.picture.path)
        self.api.calls.clear()
        self.assertEqual(self.run_sync(failed_only=True)['counts'], {'失败': 1})
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.store.result(self.picture.path).status, '已保存')

    def test_stop_after_import_persists_step_and_resumes_without_importing_again(self):
        control = BatchControl()
        self.api.hook = lambda request: control.request('paused') if request.url.path == '/add_files/add_file' else None
        session = SyncSession(self.root, SETTINGS, control, client_factory=self.api.factory)
        from image_upgrader.batch import BatchHalt
        try:
            with self.assertRaises(BatchHalt):
                session.sync_path(self.picture.path)
        finally:
            self.assertEqual(session.finish()['counts'], {'待同步': 1})
        self.api.hook = None
        self.assertEqual(self.run_sync(pending_only=True)['counts'], {'已同步': 1})
        self.assertEqual(self.api.count('/add_files/add_file'), 1)

    def test_external_change_during_import_does_not_change_snapshot_or_submit_metadata(self):
        self.save_tags()
        def change(request):
            if request.url.path == '/add_files/add_file':
                Image.new('RGB', (64, 48), 'blue').save(self.picture.path)
        self.api.hook = change
        self.assertEqual(self.run_sync()['counts'], {'失败': 1})
        self.assertIn(self.picture.fingerprint, self.api.imported)
        self.assertNotEqual(fingerprint(self.picture.path), self.picture.fingerprint)
        self.assertEqual(self.api.count('/add_tags/add_tags'), 0)
        self.assertEqual(self.api.count('/add_urls/associate_url'), 0)
        self.assertEqual(self.store.result_for(self.picture).status, '无需替换')

    def test_metadata_change_sends_new_payload_and_explicit_sync_rechecks_import(self):
        self.save_tags()
        self.run_sync()
        self.save_tags(('artist:test_artist', 'green_hair'))
        self.assertEqual(self.run_sync()['counts'], {'已同步': 1})
        self.assertEqual(self.api.count('/add_tags/add_tags'), 2)
        self.assertEqual(self.api.count('/add_files/add_file'), 1)
        self.run_sync(paths=[self.picture.path], force=True)
        self.assertEqual(self.api.count('/add_files/add_file'), 2)

    def test_failed_explicit_recheck_invalidates_old_delivery_evidence(self):
        self.run_sync()
        self.api.imported.clear()
        self.api.import_status = 3
        self.assertEqual(self.run_sync(force=True)['counts'], {'失败': 1})
        self.assertEqual(self.run_sync()['counts'], {'失败': 1})
        self.assertEqual(self.api.count('/add_files/add_file'), 3)

    def test_unprocessed_files_and_unverified_search_urls_are_not_automatically_associated(self):
        self.store.connection.execute('DELETE FROM tag_records')
        self.store.connection.commit()
        Image.new('RGB', (100, 100), 'green').save(self.root / 'unprocessed.png')
        raw = inspect_picture(self.root / 'unprocessed.png')
        self.assertIsNone(sync_payload(self.store, raw))
        batch = self.store.create_batch(BatchOptions(), [self.picture])
        self.store.write_result(batch, BatchItemResult(self.picture, '分辨率相同', source_url=URL,
                                                     source_results=[{'url': URL}], evidence=[]))
        payload = sync_payload(self.store, self.picture)
        self.assertEqual(payload['urls'], [])
        self.assertEqual(self.run_sync()['counts'], {'已入库待标签': 1})
        self.assertEqual(self.api.count('/add_urls/associate_url'), 0)
        self.assertEqual(self.run_sync(paths=[raw.path])['counts'], {'已入库待标签': 1})

    def test_network_error_is_sanitized_and_remaining_items_get_failure_checkpoints(self):
        def broken(request):
            raise httpx.ConnectError('private key ' + KEY, request=request)
        self.api.factory = lambda settings, key: HydrusClient(settings, key, transport=httpx.MockTransport(broken))
        self.save_tags()
        self.assertEqual(self.run_sync()['counts'], {'失败': 1})
        job = self.store.job(SETTINGS.target, self.picture.path)
        self.assertNotIn(KEY, job['reason'])
        self.assertIn('无法连接', job['reason'])

    def test_adapter_retains_completed_image_result_when_hydrus_offline(self):
        class Pool:
            def search(self, *args, **kwargs):
                return SearchOutcome([])
            def availability(self):
                return 'ready', 0
        # Use a new path so the existing completed result is not skipped by the image worker.
        Image.new('RGB', (75, 55), 'yellow').save(self.root / 'new.png')
        self.api.fail['/api_version'] = 503
        runner = BatchRunner(self.root, Pool(), self.base / 'profiles', options=BatchOptions(query_interval=0))
        adapter = HydrusBatchAdapter(runner, SETTINGS, self.api.factory)
        summary = adapter.run()
        self.assertEqual(summary['status'], 'completed')
        self.assertEqual(summary['counts'], {'未找到来源': 1})
        self.assertEqual(summary['hydrus']['counts'], {'失败': 1})
        current = inspect_picture(self.root / 'new.png')
        self.assertEqual(self.store.result_for(current).status, '未找到来源')
        self.assertEqual(self.store.job(SETTINGS.target, current.path)['payload']['markers'],
                         ['标签:未被标签', '标签:无来源'])

    def test_empty_and_failed_tags_import_with_marker_and_later_clear_it(self):
        for status in ('失败','待人工','无可用标签','未处理','处理中'):
            with self.subTest(status=status):
                self.store.record(TagResult(self.picture,status=status,tags=[Tag('stale_tag')],reason='Danbooru HTTP 503'))
                self.assertEqual(self.run_sync()['counts'],{'已入库待标签':1})
                job=self.store.job(SETTINGS.target,self.picture.path)
                self.assertFalse(job['payload']['tags_done'])
                self.assertEqual(self.store.result(self.picture.path).status,status)
        Path(str(self.picture.path)+'.txt').unlink()
        self.store.write_tags(TagResult(self.picture,tags=[]))
        self.assertEqual(self.run_sync()['counts'],{'已入库待标签':1})
        mark = [json.loads(call.content) for call in self.api.calls if call.url.path == '/add_tags/add_tags']
        self.assertEqual(len(mark),1)
        self.assertEqual(mark[0]['service_keys_to_actions_to_tags'][SETTINGS.service_key], {'0':['标签:未被标签']})
        self.save_tags()
        self.assertEqual(self.run_sync(failed_only=True)['counts'],{'已同步':1})
        self.assertEqual(self.api.count('/add_files/add_file'),1)
        actions = [json.loads(call.content) for call in self.api.calls if call.url.path == '/add_tags/add_tags']
        self.assertEqual(len(actions),3)
        self.assertEqual(actions[-1]['service_keys_to_actions_to_tags'][SETTINGS.service_key], {'1':['标签:未被标签']})

    def test_legacy_image_only_success_is_reclassified_and_tags_can_be_added_without_reimport(self):
        self.store.record_sync(SETTINGS.target,self.picture.path,self.picture.fingerprint,'已同步','legacy',
            {'tags':[],'urls':[],'digest':'empty-legacy','imported':True,'tags_done':True,'urls_done':True})
        self.store.mark_delivered(SETTINGS.target,self.picture.fingerprint,'empty-legacy')
        self.store.connection.execute("DELETE FROM hydrus_sync_meta WHERE name='nonempty_tags_v1'")
        self.store.connection.commit()
        self.store.close()
        self.store=SyncStore(self.root)
        job=self.store.job(SETTINGS.target,self.picture.path)
        self.assertEqual(job['status'],'等待标签')
        self.assertFalse(job['payload']['tags_done'])
        self.assertTrue(job['payload']['imported'])
        self.api.imported.add(self.picture.fingerprint)
        self.assertEqual(self.run_sync(failed_only=True)['counts'],{'已同步':1})
        self.assertEqual(self.api.count('/add_files/add_file'),0)
        self.assertEqual(self.api.count('/add_tags/add_tags'),1)

    def test_real_local_http_transport_imports_snapshot_with_proxy_bypassed(self):
        api = self.api
        api.asserted_headers = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def handle_api(self):
                body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                api.asserted_headers.append(self.headers.get('Hydrus-Client-API-Access-Key'))
                response = api(httpx.Request(self.command, 'http://localhost' + self.path,
                                            headers=dict(self.headers), content=body))
                self.send_response(response.status_code)
                self.send_header('Content-Length', str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)
            do_GET = handle_api
            do_POST = handle_api
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            self.save_tags()
            settings = replace(SETTINGS, endpoint=f'http://127.0.0.1:{server.server_port}')
            with patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:1', 'HTTPS_PROXY': 'http://127.0.0.1:1'}):
                summary = sync_directory(self.root, settings, [False], lambda _: None)
            self.assertEqual(summary['counts'], {'已同步': 1})
            self.assertTrue(all(header == KEY for header in api.asserted_headers))
            self.assertTrue(all(KEY not in str(call.url) for call in api.calls))
            self.assertEqual(api.count('/add_files/add_file'), 1)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)

    def test_real_tag_and_combined_workers_sync_actual_current_path_and_reuse_sources(self):
        from test_batch import FakePool, scene
        from image_upgrader.core import import_candidate
        from image_upgrader.sources import SearchResult
        from image_upgrader.tags import SourceMetadata
        from image_upgrader.tagger import TagRunner
        source_url = 'https://danbooru.donmai.us/posts/1'
        large = self.base / 'large.jpg'
        scene((600, 400)).save(large, quality=98)
        for mode in ('tag', 'combined', 'combined_tag_failure'):
            with self.subTest(mode=mode):
                case = self.base / mode
                root = case / 'images'
                root.mkdir(parents=True)
                scene((600, 400)).resize((150, 100)).save(root / 'local.png')
                calls = []
                class Sources:
                    def __init__(self, *args, **kwargs): pass
                    def __enter__(self): return self
                    def __exit__(self, *args): pass
                    def fetch(self, url, local, folder, retry):
                        calls.append(url)
                        return [replace(import_candidate(large, folder, url), platform='Danbooru')]
                    def metadata(self, url):
                        if mode == 'combined_tag_failure':
                            raise ValueError('模拟标签权限失败')
                        return SourceMetadata(url, 'Danbooru', [Tag('作者', 'artist'), Tag('blue_hair')])
                pool = FakePool([SearchOutcome([SearchResult(source_url, 'Danbooru', 95)])])
                if mode == 'tag':
                    runner = TagRunner(root, pool, case / 'profiles', source_factory=Sources)
                else:
                    runner = BatchRunner(root, pool, case / 'profiles', options=BatchOptions(write_tags=True, query_interval=0), source_factory=Sources)
                api = FakeAPI()
                summary = HydrusBatchAdapter(runner, SETTINGS, api.factory).run()
                self.assertEqual(summary['status'], 'completed')
                self.assertEqual(summary['hydrus']['counts'], {'已入库待标签' if mode == 'combined_tag_failure' else '已同步': 1})
                self.assertEqual(pool.calls, 1)
                self.assertEqual(calls, [source_url])
                actual = root / ('local.png' if mode == 'tag' else 'local.jpg')
                self.assertTrue(actual.exists())
                state = SyncStore(root)
                try:
                    self.assertEqual(state.job(SETTINGS.target, actual)['fingerprint'], fingerprint(actual))
                    self.assertEqual(state.result(actual).status, '失败' if mode == 'combined_tag_failure' else '已保存')
                    if mode != 'tag':
                        result = state.result_for(inspect_picture(actual))
                        self.assertEqual(result.status, '已替换')
                        self.assertTrue(Path(result.backup).is_file())
                finally:
                    state.close()
                self.assertEqual(api.count('/add_files/add_file'), 1)
                self.assertEqual(api.count('/add_tags/add_tags'), 1)


class HydrusUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_connect_save_and_background_sync_owns_its_database_and_returns_controls(self):
        from image_upgrader.app import Window
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temporary:
            base = Path(temporary)
            root = base / 'images'
            root.mkdir()
            Image.new('RGB', (64, 48), 'red').save(root / 'one.png')
            api = FakeAPI()
            with patch('image_upgrader.app.PROFILES', base / 'profiles'), \
                 patch('image_upgrader.app.get_api_key', return_value=''), \
                 patch('image_upgrader.hydrus_ui.HydrusClient', side_effect=api.factory), \
                 patch('image_upgrader.hydrus.keyring.set_password'), \
                 patch('image_upgrader.hydrus_sync.access_key', return_value=KEY):
                w = Window()
                w.key_timer.stop()
                w.automation_timer.stop()
                def wait():
                    loop = QEventLoop()
                    w.thread.finished.connect(loop.quit)
                    timer = QTimer()
                    timer.setSingleShot(True)
                    timer.timeout.connect(loop.quit)
                    timer.start(5000)
                    if w.task_running():
                        loop.exec()
                    timer.stop()
                    w.thread.finished.disconnect(loop.quit)
                    self.app.processEvents()
                    self.assertFalse(w.task_running())
                try:
                    w.hydrus_key.setText(KEY)
                    w.test_hydrus()
                    self.assertFalse(w.hydrus_key.isEnabled())
                    wait()
                    self.assertEqual(w.hydrus_service.currentData(), SERVICE)
                    self.assertTrue(w.hydrus_key.isEnabled())
                    w.save_hydrus()
                    self.assertEqual(w.hydrus_key.text(), '')
                    self.assertFalse(w.hydrus_config.auto_sync)
                    w.root, w.store = root, SyncStore(root)
                    picture = inspect_picture(root / 'one.png')
                    w.scanned(([picture], []))
                    w.files.setCurrentRow(0)
                    import image_upgrader.hydrus_ui as ui
                    original = sync_directory
                    def sync(*args, **kwargs):
                        return original(*args, **kwargs, client_factory=api.factory)
                    with patch.object(ui, 'sync_directory', side_effect=sync):
                        w.start_hydrus(selected=True)
                        wait()
                    self.assertEqual(w.store.job(SETTINGS.target, picture.path)['status'], '已入库待标签')
                    self.assertIn('已入库待标签', w.hydrus_picture_status.text())
                    self.assertTrue(w.choose_button.isEnabled())
                    self.assertTrue(all(thread != threading.get_ident() for thread in api.threads))
                    self.assertNotIn(KEY, w.log.toPlainText())
                    w.hydrus_config = replace(w.hydrus_config, auto_sync=True)
                    w.store.write_tags(TagResult(picture, tags=[Tag('manual_tag')], manual=True))
                    w.open_settings(3)
                    w.queue_hydrus([picture])
                    self.app.processEvents()
                    self.assertEqual(w.store.job(SETTINGS.target, picture.path)['status'], '待同步')
                    self.assertFalse(w.task_running())
                    w.settings_dialog.close()
                    with patch.object(ui, 'sync_directory', side_effect=sync):
                        self.assertTrue(w.dispatch_hydrus_pending())
                        wait()
                    self.assertEqual(w.store.job(SETTINGS.target, picture.path)['status'], '已同步')
                    self.assertEqual(api.count('/add_tags/add_tags'), 3)
                finally:
                    w.close()


if __name__ == '__main__':
    unittest.main()
