"""Local fixtures and mocked HTTP only; no real accounts or platform requests."""
import contextlib
import io
import json
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.request import Request

import pdd_http
from pdd_tool.authenticated_http import (
    ProductRedirectGuard, cookies_from_chrome, cookies_from_file,
    fetch_product, load_local_login, response_product_state, scoped_cookie_jar,
    chrome_advertises_debugging, discover_chrome_endpoint, wait_for_chrome_endpoint,
)
from pdd_tool.core import Store, ToolError


URL = 'https://mobile.yangkeduo.com/goods2.html?goods_id=999999'
SECRET = 'synthetic-cookie-value-only-for-tests'


def cookie(**changes):
    item = dict(name='session', value=SECRET, domain='.yangkeduo.com',
                path='/', expires=-1, secure=True, httpOnly=True)
    item.update(changes)
    return item


def payload(title='本地测试商品'):
    return {'store': {'initDataObj': {'needLogin': False, 'goods': {
        'goods_id': '999999', 'goods_name': title,
        'gallery': ['https://images.example/main.png'],
        'skus': [{'sku_id': 'fixture-sku', 'group_price': 100,
                  'normal_price': 200, 'quantity': 0,
                  'specs': [{'spec_key': '颜色', 'spec_value': '红色'}]}],
    }}}}


class LocalCookieTests(unittest.TestCase):
    def test_chrome_consent_advertisement_discovery_without_port_scan_or_cookie_read(self):
        with tempfile.TemporaryDirectory() as root, \
             patch.dict('os.environ', {'LOCALAPPDATA':root}):
            self.assertFalse(chrome_advertises_debugging())
            path = Path(root) / 'Google/Chrome/User Data/DevToolsActivePort'
            path.parent.mkdir(parents=True); path.write_text('12345\n/devtools/browser', encoding='utf-8')
            with patch('pdd_tool.authenticated_http.subprocess.run') as process:
                self.assertEqual(discover_chrome_endpoint(), 'chrome')
                self.assertEqual(wait_for_chrome_endpoint(1), 'chrome')
            process.assert_not_called()

    def test_wait_for_chrome_times_out_without_creating_a_browser(self):
        with patch('pdd_tool.authenticated_http.discover_chrome_endpoint', return_value=None), \
             patch('pdd_tool.authenticated_http.chrome_advertises_debugging', return_value=False), \
             patch('pdd_tool.authenticated_http.time.monotonic', side_effect=[0, 0, 2, 2]), \
             patch('pdd_tool.authenticated_http.time.sleep'):
            self.assertIsNone(wait_for_chrome_endpoint(1, lambda _: None))

    def test_matching_cookie_flags_and_expired_unrelated_paths(self):
        jar = scoped_cookie_jar([
            cookie(), cookie(name='expired', expires=10),
            cookie(name='wrong-host', domain='.example.com'),
            cookie(name='wrong-path', path='/goods'),
            cookie(name='host-only', domain='yangkeduo.com'),
            cookie(name='secure-host', domain='mobile.yangkeduo.com'),
        ], URL, timestamp=100)
        request = Request(URL)
        jar.add_cookie_header(request)
        self.assertEqual({item.name for item in jar}, {'session', 'secure-host'})
        self.assertIn('session=', request.get_header('Cookie'))
        self.assertTrue(next(iter(jar)).has_nonstandard_attr('HttpOnly'))
        for address in ['https://mms.pinduoduo.com/', 'https://example.com/',
                        'http://mobile.yangkeduo.com/']:
            other = Request(address); jar.add_cookie_header(other)
            self.assertIsNone(other.get_header('Cookie'))

    def test_host_only_cookie_does_not_leak_to_subdomain(self):
        jar = scoped_cookie_jar([cookie(domain='mobile.yangkeduo.com')], URL)
        other = Request('https://other.mobile.yangkeduo.com/goods2.html')
        jar.add_cookie_header(other)
        self.assertIsNone(other.get_header('Cookie'))

    def test_partition_and_header_injection_fail_without_secret_output(self):
        for changes, code in [({'partitionKey': 'https://example.com'}, 'COOKIE_PARTITION_UNSUPPORTED'),
                              ({'value': SECRET + '\r\nInjected: yes'}, 'COOKIE_INVALID'),
                              ({'name': 'bad;name'}, 'COOKIE_INVALID')]:
            with self.subTest(changes=changes), self.assertRaises(ToolError) as error:
                scoped_cookie_jar([cookie(**changes)], URL)
            self.assertEqual(error.exception.code, code)
            self.assertNotIn(SECRET, str(error.exception))

    def test_explicit_file_supports_list_and_storage_state_only(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'state.json'
            for content in [[cookie()], {'cookies': [cookie()], 'origins': []}]:
                path.write_text(json.dumps(content), encoding='utf-8')
                self.assertEqual(cookies_from_file(path), [cookie()])
            path.write_text(json.dumps({'unexpected': SECRET}), encoding='utf-8')
            with self.assertRaises(ToolError) as error: cookies_from_file(path)
            self.assertNotIn(SECRET, str(error.exception))

    def test_chrome_read_is_scoped_and_never_navigates_or_closes(self):
        browser = MagicMock(); context = MagicMock(); page = MagicMock()
        page.url = URL; context.pages = [page]; browser.contexts = [context]
        context.cookies.return_value = [cookie()]
        with patch('pdd_tool.authenticated_http.connected_browser',
                   return_value=contextlib.nullcontext(browser)):
            self.assertEqual(cookies_from_chrome('http://127.0.0.1:9222', URL), [cookie()])
        context.cookies.assert_called_once_with([URL])
        browser.close.assert_not_called(); context.close.assert_not_called()
        page.goto.assert_not_called(); page.close.assert_not_called()

    def test_multiple_chrome_contexts_are_not_guessed(self):
        browser = MagicMock(); context = MagicMock(); page = MagicMock()
        page.url = URL; context.pages = [page]; browser.contexts = [context, context]
        with patch('pdd_tool.authenticated_http.connected_browser',
                   return_value=contextlib.nullcontext(browser)), self.assertRaises(ToolError):
            cookies_from_chrome('http://127.0.0.1:9222', URL)
        context.cookies.assert_not_called()

    def test_no_source_stops_before_network_or_browser_launch(self):
        with patch('pdd_tool.authenticated_http.discover_chrome_endpoint', return_value=None), \
             patch('pdd_tool.authenticated_http.cookies_from_chrome') as read, \
             patch('urllib.request.build_opener') as network, self.assertRaises(ToolError) as error:
            load_local_login(URL)
        self.assertEqual(error.exception.code, 'LOCAL_LOGIN_SOURCE_REQUIRED')
        read.assert_not_called(); network.assert_not_called()


class AuthenticatedHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.jar = scoped_cookie_jar([cookie()], URL)

    def tearDown(self):
        self.store.close(); self.temp.cleanup()

    def run_response(self, content, status=200, final_url=URL, content_type='text/html'):
        response = MagicMock()
        response.__enter__.return_value = response
        response.code = status; response.geturl.return_value = final_url
        response.headers = Message(); response.headers['Content-Type'] = content_type
        response.read.return_value = content.encode('utf-8')
        with patch('pdd_tool.authenticated_http.urllib.request.build_opener') as build:
            opener = build.return_value; opener.open.return_value = response
            result = fetch_product(self.store, URL, self.jar, 'test_session')
        opener.open.assert_called_once()
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.full_url, URL)
        self.assertNotIn('Cookie', dict(request.header_items()))  # CookieJar handles scoping.
        return result

    def test_product_candidate_preserves_zero_stock_both_prices_and_no_secret_evidence(self):
        html = '<title>' + SECRET + '</title><script>window.rawData=' + json.dumps(payload(SECRET)) + ';</script>'
        result = self.run_response(html)
        self.assertEqual(result['status'], 'partial_product_read')
        self.assertFalse(result['full_collection_verified'])
        product = self.store.product('999999')
        self.assertFalse(product['live_mapping_validated'])
        self.assertEqual(product['skus'][0]['stock'], 0)
        self.assertEqual(product['skus'][0]['group_price_cents'], 100)
        self.assertEqual(product['skus'][0]['single_price_cents'], 200)
        self.assertIsNone(product['attributes'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM drafts').fetchone()[0], 0)
        self.store.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        for path in Path(self.temp.name).rglob('*'):
            if path.is_file(): self.assertNotIn(SECRET.encode(), path.read_bytes(), str(path))
        self.assertFalse(any(Path(self.temp.name).rglob('response-body*')))

    def test_platform_rejection_or_login_never_inserts_product(self):
        for status, body, reason in [
            (403, 'forbidden', 'ACCESS_RESTRICTED'),
            (429, 'rate limited', 'ACCESS_RESTRICTED'),
            (200, '<body>请完成验证</body>', 'SECURITY_CHALLENGE'),
            (200, '<script>window.rawData={"store":{"initDataObj":{"needLogin":true}}};</script>', 'PRODUCT_LOGIN_REQUIRED'),
        ]:
            with self.subTest(status=status, reason=reason):
                result = self.run_response(body, status)
                self.assertEqual(result['reason_code'], reason)
                self.assertEqual(result['initial_get_attempts'], 1)
                self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM products').fetchone()[0], 0)

    def test_mismatched_redirect_product_not_saved(self):
        data = payload(); data['store']['initDataObj']['goods']['goods_id'] = '111111'
        result = self.run_response(json.dumps(data), final_url=URL.replace('999999', '111111'),
                                   content_type='application/json')
        self.assertEqual(result['reason_code'], 'PRODUCT_ID_MISMATCH')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM products').fetchone()[0], 0)

    def test_redirects_block_external_merchant_and_login_before_following(self):
        guard = ProductRedirectGuard()
        for address in ['https://example.com/', 'https://mms.pinduoduo.com/',
                        'http://mobile.yangkeduo.com/', 'https://mobile.yangkeduo.com/login.html']:
            with self.subTest(address=address), self.assertRaises(ToolError):
                guard.redirect_request(Request(URL), None, 302, 'Found', Message(), address)
        allowed = guard.redirect_request(Request(URL), None, 302, 'Found', Message(), URL)
        self.assertEqual(allowed.full_url, URL)

    def test_json_literal_parser_never_executes_javascript(self):
        expected = payload()['store']['initDataObj']['goods']
        self.assertEqual(response_product_state(json.dumps(payload()), 'application/json')['goods'], expected)
        for text in ['<script>window.rawData=JSON.parse("x")</script>',
                     '<script>window.rawData=(()=>{throw Error()})()</script>',
                     '<body>no state</body>']:
            self.assertIsNone(response_product_state(text, 'text/html')['goods'])

    def test_explicit_http_returns_honest_missing_session(self):
        with patch.object(pdd_http, 'PROJECT', Path(self.temp.name)), \
             patch.object(pdd_http, 'load_local_login', side_effect=ToolError('LOCAL_LOGIN_SOURCE_REQUIRED', 'missing session')), \
             patch.object(pdd_http, 'fetch_product') as fetch, \
             patch.object(pdd_http, 'open_local_chrome', return_value={'local_chrome_open_requested':True}) as open_chrome, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pdd_http.main([URL, '--http-read']), 2)
        fetch.assert_not_called()
        open_chrome.assert_not_called()
        self.assertIn('LOCAL_LOGIN_SOURCE_REQUIRED', output.getvalue())

    def test_browser_read_without_endpoint_never_creates_independent_session(self):
        with patch.object(pdd_http, 'PROJECT', Path(self.temp.name)), \
             patch.object(pdd_http, 'discover_chrome_endpoint', return_value=None), \
             patch.object(pdd_http, 'open_local_chrome', return_value={'local_chrome_open_requested':True}), \
             patch.object(pdd_http, 'attached_browser_read') as attach, \
             patch('playwright.sync_api.sync_playwright') as playwright, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pdd_http.main([URL, '--browser-read']), 2)
        attach.assert_not_called(); playwright.assert_not_called()
        self.assertIn('LOCAL_LOGIN_SOURCE_REQUIRED', output.getvalue())

    def test_default_reads_existing_page_without_opening_any_browser(self):
        with patch.object(pdd_http, 'PROJECT', Path(self.temp.name)), \
             patch.object(pdd_http, 'discover_chrome_endpoint', return_value='chrome'), \
             patch.object(pdd_http, 'open_local_chrome') as launch, \
             patch.object(pdd_http, 'attached_browser_read', return_value={'status':'partial_product_read'}) as read, \
             patch.object(pdd_http, 'fetch_product') as fetch, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pdd_http.main([URL]), 0)
        read.assert_called_once(); launch.assert_not_called(); fetch.assert_not_called()

    def test_open_only_does_not_claim_connection_or_collection(self):
        with patch.object(pdd_http, 'PROJECT', Path(self.temp.name)), \
             patch.object(pdd_http, 'open_local_chrome', return_value={'local_chrome_open_requested':True}), \
             patch.object(pdd_http, 'load_local_login') as login, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pdd_http.main([URL, '--open-only']), 0)
        login.assert_not_called()
        self.assertIn('"existing_browser_connected": false', output.getvalue())
        self.assertIn('"full_collection_verified": false', output.getvalue())

    def test_existing_page_capture_persists_only_product_candidate(self):
        page = MagicMock(); page.url = URL; page.title.return_value = '商品'
        page.evaluate.return_value = {'need_login':False, 'goods':payload()['store']['initDataObj']['goods']}
        with patch.object(pdd_http, 'existing_product_page', return_value=contextlib.nullcontext(page)), \
             patch.object(pdd_http, 'check_block'), \
             patch.object(pdd_http, 'evidence', return_value=Path(self.temp.name)):
            result = pdd_http.attached_browser_read(self.store, URL, 'chrome')
        self.assertEqual(result['status'], 'partial_product_read')
        self.assertEqual(self.store.product('999999')['skus'][0]['stock'], 0)
        self.assertTrue((Path(self.temp.name) / 'product-candidate.json').is_file())
        page.goto.assert_not_called(); page.close.assert_not_called()
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM drafts').fetchone()[0], 0)


if __name__ == '__main__': unittest.main()
