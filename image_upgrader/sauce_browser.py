"""Visible API uploads and human verification in the same dedicated browser."""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright


class BrowserAccessError(RuntimeError):
    pass


def sauce_origin(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in ("saucenao.com", "www.saucenao.com") and parsed.port in (None, 443)


class SauceBrowserClient:
    def __init__(self, profiles=None, progress=None, wait=None, verification_timeout=180):
        self.profiles = profiles or Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ImageUpgrader" / "profiles"
        self.notify = progress or (lambda message: None)
        self.check_cancel = wait or (lambda seconds: None)
        self.verification_timeout = verification_timeout
        self.playwright = self.context = self.page = None
        self.latest_response = None
        self.redirect_blocked = False
        self.last_upload = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            if self.context:
                try:
                    self.context.close()
                except PlaywrightError:
                    pass
        finally:
            if self.playwright:
                self.playwright.stop()

    def _guard_redirect(self, route):
        request = route.request
        root = request
        while root.redirected_from:
            root = root.redirected_from
        if (root.method == "POST" and sauce_origin(root.url)
                and urlparse(root.url).path == "/search.php" and not sauce_origin(request.url)):
            self.redirect_blocked = True
            route.abort()
        else:
            route.fallback()

    def _on_response(self, response):
        request = response.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            self.latest_response = response

    def _on_console(self, message):
        # Chromium also enforces form-action on redirects; routing alone may only see the first hop.
        if 'form-action' in message.text and re.search(r'violat|refused', message.text, re.I):
            self.redirect_blocked = True

    def _same_origin(self):
        if self.redirect_blocked or not sauce_origin(self.page.url):
            raise BrowserAccessError("SauceNAO 窗口离开本站或发生跨站重定向，已阻止继续发送 API Key；请重试")

    @staticmethod
    def _read(response):
        if response is None:
            raise httpx.TransportError("SauceNAO 浏览器未取得服务器响应")
        return httpx.Response(response.status, text=response.text(),
                              headers={name: value for name, value in response.headers.items()
                                       if name.lower() in ("retry-after", "content-type", "cf-mitigated")},
                              request=httpx.Request("POST", "https://saucenao.com/search.php"))

    @staticmethod
    def _api_response(response):
        try:
            payload = response.json()
        except ValueError:
            return False
        return isinstance(payload, dict) and isinstance(payload.get("header"), dict)

    def _verification_page(self, response):
        return (response.headers.get("cf-mitigated") == "challenge" or bool(re.search(
            r"checking your browser|just a moment|cloudflare ray id|verify (?:that )?you are human|challenge-platform",
            response.text, re.I)) or self.page.locator('input[type="password"]').count() > 0)

    def _verify(self, initial):
        """Wait for the user; return API/error response, or None for a normal upload page."""
        self.notify("SauceNAO 上传请求遇到网站验证/登录页。请在当前查询窗口手动完成验证，保持窗口打开；程序最多等待3分钟，可用暂停、停止或中断结束。网页登录与 API Key 认证分别判断")
        deadline = time.monotonic() + self.verification_timeout
        seen = initial
        while True:
            self.check_cancel(0)
            if self.page.is_closed():
                raise BrowserAccessError("SauceNAO 查询窗口被关闭，尚未取得 API 结果；请重新查询，并在验证完成后保持查询窗口打开")
            self._same_origin()
            newest = self.latest_response
            if newest is not None and newest is not seen:
                seen = newest
                response = self._read(newest)
                if self._api_response(response) or response.status_code >= 500:
                    return response
                if not self._verification_page(response):
                    if response.status_code >= 400:
                        return response
                    if self.page.locator('input[type="file"]').count() > 0:
                        return None
            if time.monotonic() >= deadline:
                raise BrowserAccessError("SauceNAO 网站验证等待超时，未取得 API 查询结果；网页登录成功不代表上传请求已获允许，也不代表 API Key 无效或额度耗尽。请检查查询窗口中的网站提示后重试")
            # Pump navigation events without automated CAPTCHA interaction or polling requests.
            self.page.wait_for_timeout(200)

    def _upload(self, data, files):
        self._same_origin()
        # Independent of the site's upload form and onchange handler. Credentials stay in the POST body.
        upload = self.page.evaluate_handle("""() => {
            window.__imageUpgraderFormBlocked=false;
            document.addEventListener('securitypolicyviolation',event => {
                if(event.effectiveDirective==='form-action') window.__imageUpgraderFormBlocked=true;
            },{once:true});
            const policy=document.createElement('meta'); policy.httpEquiv='Content-Security-Policy';
            policy.content='form-action https://saucenao.com https://www.saucenao.com';
            document.head.append(policy);
            const form=document.createElement('form'); form.method='POST';
            form.action='https://saucenao.com/search.php'; form.enctype='multipart/form-data';
            const input=document.createElement('input'); input.type='file'; input.name='file';
            form.append(input); return input;
        }""")
        try:
            upload.set_input_files(files["file"][1].name)
            with self.page.expect_navigation(wait_until="domcontentloaded", timeout=40000) as navigation:
                upload.evaluate("""(input,fields) => {
                    const form=input.parentElement;
                    for (const [name,value] of Object.entries(fields)) {
                        const field=document.createElement('input'); field.type='hidden';
                        field.name=name; field.value=String(value); form.append(field);
                    }
                    document.body.append(form); form.submit();
                }""", data)
            self.last_upload = time.monotonic()
            return navigation.value
        finally:
            try:
                upload.dispose()
            except PlaywrightError:
                pass

    def post(self, url, data, files):
        from .sources import _launch_site_browser
        if url != "https://saucenao.com/search.php":
            raise BrowserAccessError("SauceNAO 连接仅允许向固定的 HTTPS API 地址上传")
        try:
            if self.context is None:
                self.playwright = sync_playwright().start()
                try:
                    self.context = _launch_site_browser(self.playwright, "SauceNAO", Path(self.profiles))
                except Exception as exc:
                    raise BrowserAccessError("SauceNAO 专用浏览器无法打开，请关闭专用登录窗口后重试") from exc
            if self.page is None:
                self.redirect_blocked = False
                self.latest_response = None
                self.page = self.context.new_page()
                self.page.route("**/*", self._guard_redirect)
                self.page.on("response", self._on_response)
                self.page.on("console", self._on_console)
                initial = self.page.goto("https://saucenao.com/", wait_until="domcontentloaded", timeout=40000)
                self._same_origin()
                home = self._read(initial)
                if self._verification_page(home):
                    verified = self._verify(initial)
                    if verified is not None:
                        return verified
                elif home.status_code >= 400:
                    return home
            for attempt in range(2):
                self.check_cancel(0)
                if self.last_upload is not None:
                    # One resubmission after human login returns to the upload page, respecting request spacing.
                    deadline = self.last_upload + 8
                    while time.monotonic() < deadline:
                        self.check_cancel(0)
                        self.page.wait_for_timeout(200)
                raw = self._upload(data, files)
                self._same_origin()
                response = self._read(raw)
                if self._api_response(response) or not self._verification_page(response):
                    return response
                verified = self._verify(raw)
                if verified is not None:
                    return verified
                if attempt:
                    raise BrowserAccessError("SauceNAO 验证后仍回到上传页，未取得 API 结果；已停止重复上传，请检查网站访问权限")
            raise BrowserAccessError("SauceNAO 未返回 API 查询结果")
        except BrowserAccessError:
            raise
        except PlaywrightError as exc:
            if self.page and not self.page.is_closed():
                try:
                    self.redirect_blocked = self.redirect_blocked or self.page.evaluate('Boolean(window.__imageUpgraderFormBlocked)') is True
                except PlaywrightError:
                    pass
            if self.redirect_blocked:
                raise BrowserAccessError("SauceNAO API 发生跨站重定向或表单安全策略拒绝，已阻止继续发送 API Key") from None
            if any(term in str(exc) for term in ("ERR_CERT_AUTHORITY_INVALID", "ERR_CERT_DATE_INVALID", "ERR_CERT_COMMON_NAME_INVALID", "ERR_CERT_REVOKED")):
                raise BrowserAccessError("SauceNAO 浏览器 TLS 证书验证失败，请检查系统时间、更新 Edge/Chrome 和系统证书，并检查代理证书；程序不会忽略证书错误") from None
            if isinstance(exc, PlaywrightTimeout) or any(term in str(exc) for term in ("AbortError", "Failed to fetch", "ERR_CONNECTION", "ERR_TIMED_OUT")):
                if self.page:
                    try:
                        self.page.close()
                    except PlaywrightError:
                        pass
                    self.page = None
                raise httpx.TransportError("SauceNAO 浏览器网络请求失败") from None
            raise BrowserAccessError("SauceNAO 查询窗口已关闭或会话不可用，尚未取得 API 结果；请重新查询，并在验证完成后保持查询窗口打开") from None
