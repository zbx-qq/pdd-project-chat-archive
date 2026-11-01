"""Batch reads in the user's existing Chrome context, never a new profile."""
from __future__ import annotations

import contextlib
import time
from urllib.parse import urlsplit

from .authenticated_http import discover_chrome_endpoint
from .browser import check_block, evidence
from .browser_attach import connected_browser
from .core import ToolError, id_from_navigation, write_json
from .product_session import READ_PRODUCT_STATE, normalize_product_state
from .chrome_windows import ChromeWindow
from .ui_guard import WINDOW_SLOTS


STOP_CODES = {'LOGIN_OR_SECURITY_REQUIRED', 'SECURITY_CHALLENGE', 'ACCESS_RESTRICTED',
              'PRODUCT_LOGIN_REQUIRED', 'CDP_CONNECTION_FAILED', 'LOCAL_LOGIN_SOURCE_REQUIRED'}


class ExistingChromeCollector:
    def __init__(self, store, *, browser_connection=None, guard=None, endpoint_provider=None):
        self.store = store
        self.browser_connection = browser_connection
        self.endpoint_provider = endpoint_provider or discover_chrome_endpoint
        self.guard = guard or (lambda: None)
        self.stack = contextlib.ExitStack()
        self.owned_pages = []

    def __enter__(self):
        endpoint = self.endpoint_provider()
        if not endpoint:
            raise ToolError('LOCAL_LOGIN_SOURCE_REQUIRED', '尚未连接原Chrome，请在Chrome连接设置中允许远程调试。')
        try:
            WINDOW_SLOTS.acquire()
            self.stack.callback(WINDOW_SLOTS.release)
            connection = self.browser_connection or connected_browser
            self.browser = self.stack.enter_context(connection(endpoint))
            contexts = [c for c in self.browser.contexts if any(
                urlsplit(p.url).hostname == 'mobile.yangkeduo.com' for p in c.pages)]
            if not contexts and len(self.browser.contexts) == 1:
                contexts = list(self.browser.contexts)
            if len(contexts) != 1:
                raise ToolError('COOKIE_CONTEXT_AMBIGUOUS', '无法确定唯一的原Chrome商品会话。')
            self.window = ChromeWindow(self.browser, contexts[0],operation_guard=self.guard)
            self.stack.callback(self.window.close, keep_pages=False)
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        for page in self.owned_pages:
            try:
                page.close()
            except Exception:
                pass
        self.stack.close()  # disconnect our client only, never close the user's browser

    def collect(self, url, source):
        self.guard()
        if not self.browser.is_connected():
            raise ToolError('CDP_CONNECTION_FAILED', '原Chrome连接已断开，本批采集停止；请重新发起任务。')
        link = self.store.add_link(url, source)
        # Each item gets its own window in the SAME existing login context.
        # Never navigate a user's source tab or another worker's product page.
        page = self.window.new_page()
        response = page.goto(url, wait_until='domcontentloaded', timeout=30000)
        self.guard()
        status = response.status if response else None
        if status in {401, 403, 429}:
            raise ToolError('ACCESS_RESTRICTED', '平台拒绝访问或要求验证，本批采集已停止。')
        if status and status >= 400:
            raise ToolError('HTTP_ERROR', f'商品页面返回HTTP {status}。')
        check_block(page)
        expected = id_from_navigation(page.url) or link['goods_id']
        if link['goods_id'] and expected != link['goods_id']:
            raise ToolError('PRODUCT_ID_MISMATCH', '商品跳转ID与已登记链接不一致。')
        deadline = time.monotonic() + 10
        while True:
            self.guard()
            state = page.evaluate(READ_PRODUCT_STATE)
            if state.get('goods') or state.get('need_login') is True or time.monotonic() >= deadline:
                break
            page.wait_for_timeout(250)  # hydration observation only; no request replay
            check_block(page)
        product = normalize_product_state(state, expected)
        self.guard()
        directory = evidence(page, self.store, f"batch-product-{product['goods_id']}", body=False)
        write_json(directory / 'product.json', product)
        self.store.resolve(link['id'], product['goods_id'], 'partial', '原Chrome实际采集；商家类目与草稿适配另行核验。')
        self.store.save_product(product, directory)
        self.store.event('batch-collect', 'PRODUCT_CAPTURED', goods_id=product['goods_id'], sku_count=len(product.get('skus') or []))
        page.close()  # this task's source tab only; retain its window for the next item
        return product
