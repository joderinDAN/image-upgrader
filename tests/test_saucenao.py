import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from image_upgrader.saucenao import SauceNAOKeyPool, parse_api_keys, upload_image
from image_upgrader.sources import SERVICE, get_api_key, set_api_key

REAL_CLIENT = httpx.Client


def payload(short=10, long=100, status=0, message="", results=True):
    return {"header": {"status": status, "message": message, "short_remaining": short, "long_remaining": long},
            "results": [{"header": {"similarity": "92.5"}, "data": {"ext_urls": ["https://www.pixiv.net/artworks/123"]}}] if results else []}


class UploadImageTests(unittest.TestCase):
    def test_small_file_is_sent_unchanged(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "small.png"
            path.write_bytes(b"small")
            with upload_image(path, limit=100) as prepared:
                self.assertEqual(prepared, path)
            self.assertTrue(path.exists())

    def test_large_file_uses_temporary_jpeg_and_preserves_original(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "large.png"
            Image.new("RGB", (800, 600), "red").save(path)
            original = path.read_bytes()
            messages = []
            with upload_image(path, messages.append, limit=10) as prepared:
                self.assertNotEqual(prepared, path)
                self.assertEqual(prepared.suffix, ".jpg")
                self.assertTrue(prepared.is_file())
                self.assertEqual(path.read_bytes(), original)
                with Image.open(prepared) as image:
                    self.assertEqual(image.format, "JPEG")
            self.assertFalse(prepared.exists())
        self.assertTrue(any("SauceNAO 上传上限" in message for message in messages))


class SauceNAOPoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.path = Path(self.temp.name) / "image.png"
        self.path.write_bytes(b"test upload")
        self.calls = []
        self.now = [1000.0]

    def tearDown(self):
        self.temp.cleanup()

    def client(self, replies):
        def respond(request):
            key = re.search(rb'name="api_key"\r\n\r\n([^\r]+)', request.content).group(1).decode()
            self.calls.append(key)
            reply = replies[key].pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return patch("image_upgrader.saucenao.httpx.Client",
                     side_effect=lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(respond)))

    def pool(self, keys="secret-first secret-second"):
        return SauceNAOKeyPool(keys, clock=lambda: self.now[0])

    def test_quota_failover_and_sticky_next_query(self):
        pool = self.pool()
        messages = []
        replies = {"secret-first": [httpx.Response(200, json=payload(long=0, status=-2, message="Daily limit", results=False))],
                   "secret-second": [httpx.Response(200, json=payload()), httpx.Response(200, json=payload())]}
        with self.client(replies):
            first = pool.search(self.path, progress=messages.append)
            second = pool.search(self.path)
        self.assertEqual(len(first.results), 1)
        self.assertEqual(len(second.results), 1)
        self.assertEqual(self.calls, ["secret-first", "secret-second", "secret-second"])
        self.assertNotIn("secret-first", " ".join(messages + pool.descriptions()) + repr(pool.states))

    def test_last_allowed_success_returns_results_then_switches(self):
        pool = self.pool()
        replies = {"secret-first": [httpx.Response(200, json=payload(short=0))],
                   "secret-second": [httpx.Response(200, json=payload())]}
        with self.client(replies):
            self.assertEqual(pool.search(self.path).status, "results")
            self.assertEqual(pool.search(self.path).status, "results")
        self.assertEqual(self.calls, ["secret-first", "secret-second"])

    def test_all_limited_stops_and_does_not_repeat_during_cooldown(self):
        pool = self.pool()
        replies = {key: [httpx.Response(429, headers={"Retry-After": "90"})] for key in pool.keys()}
        with self.client(replies):
            self.assertEqual(pool.search(self.path).status, "limited")
            self.assertEqual(pool.search(self.path).status, "limited")
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(state.blocked_until >= 1090 for state in pool.states))

    def test_cooldown_expiry_retries_key(self):
        pool = self.pool("secret-first")
        replies = {"secret-first": [httpx.Response(429, headers={"Retry-After": "90"}), httpx.Response(200, json=payload())]}
        with self.client(replies):
            self.assertEqual(pool.search(self.path).status, "limited")
            self.now[0] += 91
            self.assertEqual(pool.search(self.path).status, "results")
        self.assertEqual(len(self.calls), 2)

    def test_invalid_key_fails_over_and_all_invalid_is_error(self):
        pool = self.pool()
        replies = {key: [httpx.Response(401)] for key in pool.keys()}
        with self.client(replies):
            result = pool.search(self.path)
        self.assertEqual(result.status, "error")
        self.assertTrue(all(state.disabled for state in pool.states))
        self.assertEqual(len(self.calls), 2)

    def test_server_failure_does_not_consume_other_keys(self):
        pool = self.pool()
        with self.client({"secret-first": [httpx.Response(503) for _ in range(3)]}), patch("image_upgrader.saucenao.time.sleep"):
            self.assertEqual(pool.search(self.path).status, "error")
        self.assertEqual(self.calls, ["secret-first"] * 3)

    def test_network_failure_retries_same_key_only(self):
        pool = self.pool()
        replies = {"secret-first": [httpx.ConnectError("network unavailable") for _ in range(3)]}
        with self.client(replies), patch("image_upgrader.saucenao.time.sleep"):
            with self.assertRaises(httpx.ConnectError):
                pool.search(self.path)
        self.assertEqual(self.calls, ["secret-first"] * 3)

    def test_no_results_is_distinct_from_quota_and_keys_are_deduplicated(self):
        pool = self.pool("secret-first\nsecret-first")
        with self.client({"secret-first": [httpx.Response(200, json=payload(results=False))]}):
            self.assertEqual(pool.search(self.path).status, "not_found")
        self.assertEqual(len(pool.states), 1)
        self.assertEqual(parse_api_keys("aa,bb；aa\ncc"), ["aa", "bb", "cc"])

    def test_html_403_preserves_balances_pauses_and_does_not_cycle_keys(self):
        pool=self.pool()
        pool.states[0].short_remaining,pool.states[0].long_remaining=8,123
        with self.client({'secret-first':[httpx.Response(403,text='<html>Cloudflare Ray ID</html>')]}):
            outcome=pool.search(self.path)
            second=pool.search(self.path)
        self.assertEqual((outcome.status,second.status),('blocked','blocked'))
        self.assertEqual(self.calls,['secret-first'])
        self.assertEqual((pool.states[0].short_remaining,pool.states[0].long_remaining),(8,123))
        self.assertFalse(any(s.disabled or s.daily_exhausted for s in pool.states))
        self.assertFalse(pool.daily_fallback_ready())
        self.assertEqual(pool.availability(),('access',60))
        self.assertIn('浏览器连接',outcome.message)

    def test_api_json_403_tries_other_key_and_success_sticks(self):
        pool=self.pool()
        forbidden=httpx.Response(403,json=payload(status=-1,message='API access forbidden',results=False))
        with self.client({'secret-first':[forbidden], 'secret-second':[httpx.Response(200,json=payload()),httpx.Response(200,json=payload())]}):
            self.assertEqual(pool.search(self.path).status,'results')
            self.assertEqual(pool.search(self.path).status,'results')
        self.assertEqual(self.calls,['secret-first','secret-second','secret-second'])
        self.assertFalse(pool.states[0].disabled)
        self.assertFalse(pool.states[0].daily_exhausted)
        self.assertIn('API 访问被拒绝',pool.descriptions()[0])

    def test_all_json_403_are_access_failure_not_quota_or_invalid(self):
        pool=self.pool()
        replies={key:[httpx.Response(403,json=payload(status=-1,message='Forbidden',results=False))] for key in pool.keys()}
        with self.client(replies): outcome=pool.search(self.path)
        self.assertEqual(outcome.status,'blocked')
        self.assertEqual(len(self.calls),2)
        self.assertFalse(pool.daily_fallback_ready())
        self.assertFalse(any(s.disabled for s in pool.states))

    def test_403_invalid_key_is_auth_failure_before_zero_quota(self):
        pool=self.pool()
        with self.client({'secret-first':[httpx.Response(403,json=payload(short=0,long=0,status=-1,message='Invalid API key',results=False))],
                          'secret-second':[httpx.Response(200,json=payload())]}):
            self.assertEqual(pool.search(self.path).status,'results')
        self.assertTrue(pool.states[0].disabled)
        self.assertFalse(pool.states[0].daily_exhausted)

    def test_403_placeholder_zero_balances_do_not_trigger_daily_fallback(self):
        pool=self.pool('secret-first')
        pool.states[0].short_remaining,pool.states[0].long_remaining=5,99
        with self.client({'secret-first':[httpx.Response(403,json=payload(short=0,long=0,status=-1,message='Forbidden',results=False))]}):
            self.assertEqual(pool.search(self.path).status,'blocked')
        self.assertFalse(pool.daily_fallback_ready())
        self.assertEqual((pool.states[0].short_remaining,pool.states[0].long_remaining),(5,99))

    def test_browser_transport_mode_clears_access_pause_and_reuses_key_logic(self):
        from unittest.mock import MagicMock
        pool=self.pool()
        pool._access_blocked('HTTP 403')
        pool.set_browser_mode(True)
        transport=MagicMock()
        transport.__enter__.return_value=transport
        transport.post.return_value=httpx.Response(200,json=payload())
        with patch('image_upgrader.saucenao.SauceBrowserClient',return_value=transport), patch('image_upgrader.saucenao.httpx.Client') as direct:
            self.assertEqual(pool.search(self.path).status,'results')
            direct.assert_not_called()
        self.assertEqual(transport.post.call_args.kwargs['data']['api_key'],'secret-first')
        transport.__exit__.assert_called_once()

    def test_certificate_failure_does_not_retry_or_disable_keys(self):
        pool=self.pool()
        pool.states[0].short_remaining,pool.states[0].long_remaining=8,123
        messages=[]
        with self.client({'secret-first':[httpx.ConnectError('[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed')]}):
            outcome=pool.search(self.path,progress=messages.append)
        self.assertEqual(outcome.status,'blocked')
        self.assertIn('TLS 证书验证失败',outcome.message)
        self.assertEqual(self.calls,['secret-first'])
        self.assertFalse(any(s.disabled or s.daily_exhausted for s in pool.states))
        self.assertFalse(pool.daily_fallback_ready())
        self.assertEqual((pool.states[0].short_remaining,pool.states[0].long_remaining),(8,123))

    def test_browser_verification_timeout_does_not_claim_login_or_exhaustion(self):
        from unittest.mock import MagicMock
        from image_upgrader.sauce_browser import BrowserAccessError
        pool=self.pool()
        pool.set_browser_mode(True)
        transport=MagicMock()
        transport.__enter__.return_value=transport
        transport.post.side_effect=BrowserAccessError('网站验证等待超时，未取得 API 查询结果')
        progress=MagicMock();wait=MagicMock()
        with patch('image_upgrader.saucenao.SauceBrowserClient',return_value=transport) as browser:
            outcome=pool.search(self.path,progress=progress,wait=wait)
        self.assertEqual(outcome.status,'blocked')
        self.assertIn('未取得 API',outcome.message)
        self.assertIs(browser.call_args.kwargs['progress'],progress)
        self.assertIs(browser.call_args.kwargs['wait'],wait)
        self.assertFalse(any(s.disabled or s.daily_exhausted for s in pool.states))
        self.assertEqual(transport.post.call_count,1)

    def test_api_login_prompt_with_zero_placeholders_preserves_balance(self):
        pool=self.pool()
        pool.states[0].short_remaining,pool.states[0].long_remaining=8,123
        response=httpx.Response(200,json=payload(short=0,long=0,status=-1,message='You must be logged in',results=False))
        with self.client({'secret-first':[response]}):
            outcome=pool.search(self.path)
        self.assertEqual(outcome.status,'blocked')
        self.assertIn('登录/访问权限',outcome.message)
        self.assertEqual(self.calls,['secret-first'])
        self.assertEqual((pool.states[0].short_remaining,pool.states[0].long_remaining),(8,123))
        self.assertFalse(any(s.disabled or s.daily_exhausted for s in pool.states))


class CredentialTests(unittest.TestCase):
    def test_reads_legacy_single_key(self):
        with patch("image_upgrader.sources.keyring.get_password", side_effect=[None, "legacy-secret"]):
            self.assertEqual(get_api_key(), "legacy-secret")

    def test_saves_deduplicated_keys_to_credential_manager(self):
        with patch("image_upgrader.sources.keyring.set_password") as save, patch(
            "image_upgrader.sources.keyring.delete_password"
        ) as delete:
            set_api_key("first-secret\nsecond-secret\nfirst-secret")
        self.assertEqual(save.call_args.args[:2], (SERVICE, "api-keys"))
        self.assertEqual(json.loads(save.call_args.args[2]), ["first-secret", "second-secret"])
        delete.assert_called_once_with(SERVICE, "api-key")

    def test_empty_list_removes_all_credentials(self):
        with patch("image_upgrader.sources.keyring.set_password") as save, patch(
            "image_upgrader.sources.keyring.delete_password"
        ) as delete:
            set_api_key("")
        save.assert_not_called()
        self.assertEqual(delete.call_count, 2)

    def test_reads_multiple_keys(self):
        with patch("image_upgrader.sources.keyring.get_password", return_value='["first-secret", "second-secret"]'):
            self.assertEqual(get_api_key(), "first-secret\nsecond-secret")
