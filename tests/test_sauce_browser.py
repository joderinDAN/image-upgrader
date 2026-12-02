import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, Mock, patch

from playwright.sync_api import Error as PlaywrightError

from image_upgrader.sauce_browser import BrowserAccessError, SauceBrowserClient
from image_upgrader.sources import open_login


def reply(status=200, text='<html>Home</html>', headers=None):
    response = Mock(status=status, headers=headers or {})
    response.text.return_value = text
    return response


class SauceBrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'image.jpg'
        self.path.write_bytes(b'image')
        self.context = MagicMock()
        self.page = self.context.new_page.return_value
        self.page.url = 'https://saucenao.com/'
        self.page.goto.return_value = reply()
        self.page.is_closed.return_value = False
        self.page.locator.return_value.count.return_value = 0
        self.api = reply(text='{"header":{"status":0}}')
        self.page.expect_navigation.return_value.__enter__.return_value.value = self.api
        launch = patch('image_upgrader.sources._launch_site_browser', return_value=self.context)
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        playwright = patch('image_upgrader.sauce_browser.sync_playwright')
        playwright.start()
        self.addCleanup(playwright.stop)

    def post(self, client):
        with self.path.open('rb') as file:
            return client.post('https://saucenao.com/search.php',
                               data={'api_key':'private-key', 'output_type':2, 'numres':5},
                               files={'file':(self.path.name, file, 'image/jpeg')})

    def test_native_validation_has_no_automation(self):
        stop = Event()
        with patch('image_upgrader.sources.open_native_login') as native, patch('image_upgrader.sources.sync_playwright') as automated:
            open_login('SauceNAO', Path('profiles'), stop)
        native.assert_called_once_with('SauceNAO', Path('profiles'), 'https://saucenao.com/', stop)
        automated.assert_not_called()

    def test_native_multipart_uses_dedicated_profile_and_post_body(self):
        with SauceBrowserClient(Path(self.temp.name)/'profiles') as client:
            response = self.post(client)
        self.assertEqual(self.launch.call_args.args[1], 'SauceNAO')
        upload = self.page.evaluate_handle.return_value
        upload.set_input_files.assert_called_once_with(str(self.path))
        self.page.locator.return_value.first.set_input_files.assert_not_called()
        self.assertIn("form.enctype='multipart/form-data'", self.page.evaluate_handle.call_args.args[0])
        self.assertIn("form-action https://saucenao.com https://www.saucenao.com", self.page.evaluate_handle.call_args.args[0])
        script, fields = upload.evaluate.call_args.args
        self.assertIn('form.submit()', script)
        self.assertNotIn('fetch(', script)
        self.assertEqual(fields['api_key'], 'private-key')
        self.assertNotIn('private-key', str(response.request.url))
        self.assertEqual(response.json()['header']['status'], 0)
        self.context.close.assert_called_once()
        upload.dispose.assert_called_once()

    def test_home_without_site_file_input_still_uses_api_key(self):
        self.page.locator.return_value.count.return_value = 0
        with SauceBrowserClient() as client:
            self.assertEqual(self.post(client).status_code, 200)
        self.page.locator.return_value.first.wait_for.assert_not_called()

    def test_visible_upload_challenge_waits_for_human_api_response(self):
        challenge = reply(403, 'Just a moment...', {'cf-mitigated':'challenge'})
        self.page.expect_navigation.return_value.__enter__.return_value.value = challenge
        messages = []
        def human_navigation(_):
            self.context.close.assert_not_called()
            client.latest_response = self.api
        self.page.wait_for_timeout.side_effect = human_navigation
        with SauceBrowserClient(progress=messages.append) as client:
            response = self.post(client)
        self.assertEqual(response.json()['header']['status'], 0)
        self.assertEqual(self.page.expect_navigation.call_count, 1)
        self.assertIn('保持窗口打开', messages[0])

    def test_home_challenge_waits_before_sending_credentials(self):
        self.page.goto.return_value = reply(403, 'Just a moment...')
        self.page.locator.return_value.count.return_value = 1
        # Password detection must be false on the normal home page.
        self.page.locator.side_effect = lambda selector: Mock(count=Mock(return_value=int('file' in selector)))
        def human_navigation(_):
            self.page.evaluate_handle.assert_not_called()
            client.latest_response = reply()
        self.page.wait_for_timeout.side_effect = human_navigation
        with SauceBrowserClient() as client:
            self.assertEqual(self.post(client).status_code, 200)
        self.page.evaluate_handle.assert_called_once()

    def test_plain_forbidden_never_assumes_login_or_submits(self):
        self.page.goto.return_value = reply(403, 'Access denied')
        with SauceBrowserClient() as client:
            response = self.post(client)
        self.assertEqual(response.status_code, 403)
        self.page.evaluate_handle.assert_not_called()

    def test_verification_timeout_is_not_bad_key_or_daily_limit(self):
        self.page.goto.return_value = reply(403, 'Just a moment...')
        with self.assertRaisesRegex(BrowserAccessError, '等待超时'), SauceBrowserClient(verification_timeout=0) as client:
            self.post(client)
        self.page.evaluate_handle.assert_not_called()

    def test_pause_interrupts_human_verification_and_closes_context(self):
        self.page.goto.return_value = reply(403, 'Just a moment...')
        with self.assertRaisesRegex(RuntimeError, 'paused'), SauceBrowserClient(wait=Mock(side_effect=RuntimeError('paused'))) as client:
            self.post(client)
        self.context.close.assert_called_once()
        self.page.evaluate_handle.assert_not_called()

    def test_window_closed_reports_no_api_result(self):
        self.page.goto.return_value = reply(403, 'Just a moment...')
        self.page.is_closed.return_value = True
        with self.assertRaisesRegex(BrowserAccessError, '查询窗口被关闭'), SauceBrowserClient() as client:
            self.post(client)

    def test_wrong_origin_never_submits(self):
        for url in ['https://evil.example/', 'http://saucenao.com/', 'https://saucenao.com:8443/']:
            self.page.url = url
            with self.assertRaises(BrowserAccessError), SauceBrowserClient() as client:
                self.post(client)
        self.page.evaluate_handle.assert_not_called()

    def test_cross_origin_redirect_is_aborted_before_key_forwarding(self):
        root = Mock(method='POST', url='https://saucenao.com/search.php', redirected_from=None)
        route = Mock(request=Mock(url='https://elsewhere.example/', redirected_from=root))
        client = SauceBrowserClient()
        client._guard_redirect(route)
        route.abort.assert_called_once()
        route.fallback.assert_not_called()
        self.assertTrue(client.redirect_blocked)
        route = Mock(request=root)
        client._guard_redirect(route)
        route.fallback.assert_called_once()

    def test_tls_error_is_distinct_from_login(self):
        self.page.goto.side_effect = PlaywrightError('net::ERR_CERT_AUTHORITY_INVALID')
        with self.assertRaisesRegex(BrowserAccessError, 'TLS 证书验证失败'), SauceBrowserClient() as client:
            self.post(client)
        self.page.evaluate_handle.assert_not_called()

    def test_api_error_json_is_returned_not_treated_as_query_success(self):
        self.page.expect_navigation.return_value.__enter__.return_value.value = reply(text='{"header":{"status":-3,"message":"No image uploaded"}}')
        with SauceBrowserClient() as client:
            self.assertEqual(self.post(client).json()['header']['status'], -3)

    def test_human_login_returning_home_resubmits_once_and_waits_eight_seconds(self):
        challenge = reply(403, 'Just a moment...')
        self.page.expect_navigation.return_value.__enter__.return_value.value = challenge
        self.page.locator.side_effect = lambda selector: Mock(count=Mock(return_value=int('file' in selector)))
        now=[0]
        def human_navigation(_):
            now[0] += 1
            if now[0] == 1:
                client.latest_response = reply()
                self.page.expect_navigation.return_value.__enter__.return_value.value = self.api
        self.page.wait_for_timeout.side_effect = human_navigation
        with patch('image_upgrader.sauce_browser.time.monotonic',side_effect=lambda: now[0]), SauceBrowserClient() as client:
            response=self.post(client)
        self.assertEqual(response.json()['header']['status'],0)
        self.assertEqual(self.page.expect_navigation.call_count,2)
        self.assertGreaterEqual(now[0],8)

    def test_response_listener_ignores_subresources_and_csp_rejection_is_blocked(self):
        client=SauceBrowserClient()
        client.page=self.page
        subresource=Mock()
        subresource.request.is_navigation_request.return_value=False
        client._on_response(subresource)
        self.assertIsNone(client.latest_response)
        navigation=Mock()
        navigation.request.is_navigation_request.return_value=True
        navigation.request.frame=self.page.main_frame
        client._on_response(navigation)
        self.assertIs(client.latest_response,navigation)
        client._on_console(Mock(text="Refused to send form data because it violates form-action"))
        self.assertTrue(client.redirect_blocked)


if __name__ == '__main__':
    unittest.main()
