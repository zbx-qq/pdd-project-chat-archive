"""H5 worker adapter for the same original-Chrome merchant flow as the CLI."""
from __future__ import annotations

from contextlib import ExitStack
from urllib.parse import urlsplit

from .assets import download_assets
from .browser_attach import connected_browser
from .core import ToolError
from .merchant_attribute_step import find_filled_form
from .merchant_draft_flow import preflight, save_current_draft, verify_browser_draft
from .merchant_fill import prepare_product
from .chrome_windows import ChromeWindow
from .ui_guard import WINDOW_SLOTS


class ExistingChromeMerchant:
    def __init__(self, store, store_name, image_hosts):
        self.store, self.store_name, self.image_hosts = store, store_name, image_hosts
        self.stack = ExitStack()

    def __enter__(self):
        try:
            WINDOW_SLOTS.acquire()
            self.stack.callback(WINDOW_SLOTS.release)
            self.raw_browser = self.stack.enter_context(connected_browser('chrome'))
            contexts = [c for c in self.raw_browser.contexts if any(
                urlsplit(p.url).hostname == 'mms.pinduoduo.com' for p in c.pages)]
            if len(contexts) != 1:
                raise ToolError('MERCHANT_CONTEXT_AMBIGUOUS', '请保留一个已登录目标店铺的原Chrome会话。')
            self.window = ChromeWindow(self.raw_browser, contexts[0])
            self.stack.callback(self.window.close, keep_pages=True)
            self.browser, self.context = self.window.browser, self.window.context
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        # Keep the user's browser and the filled/reopened forms available.
        self.stack.close()

    def _fill(self, prepared, progress):
        from merchant_step1 import run_step
        # A separate tab in the same signed-in context keeps earlier unsaved
        # forms intact, and doesn't depend on how many list tabs the user has.
        listing = self.context.new_page()
        result = run_step(self.browser, prepared, progress=progress, list_page=listing)
        if urlsplit(listing.url).path.rstrip('/') == '/goods/goods_list':
            listing.close()  # only the throwaway list tab we just created
        return result

    def _existing_form(self, prepared):
        # Global foreground status is not an identity when five workers run.
        page = find_filled_form(self.raw_browser, prepared, prefer_active=False)
        return self.window.adopt(page)

    def perform(self, mode, plan, *, progress, guard):
        goods_id = plan['goods_id']
        guard()
        if mode == 'verify':
            return verify_browser_draft(self.context, self.store, plan['local_draft_id'])
        prepared = prepare_product(self.store.root, goods_id, self.store_name, edited=True, require_assets=False)
        if mode in ('fill', 'save'):
            if prepared['missing_asset_urls']:
                progress({'current_stage': 'download_images', 'message': '正在下载本次商品需要的图片。'})
                download_assets(self.store, goods_id, self.image_hosts)
            prepared = prepare_product(self.store.root, goods_id, self.store_name, edited=True)
        guard()
        if mode == 'check':
            page = self._existing_form(prepared)
            page.bring_to_front()
            return preflight(page, prepared, self.store)
        if mode == 'fill':
            result = self._fill(prepared, progress)
            guard()
            return result
        if mode != 'save':
            raise ToolError('MERCHANT_MODE_INVALID', '不支持的商家操作。')
        try:
            page = self._existing_form(prepared)
        except ToolError as error:
            if error.code != 'ATTRIBUTE_FORM_NOT_FOUND':
                raise
            self._fill(prepared, progress)
            page = find_filled_form(self.browser, prepared)
        guard()
        return save_current_draft(page, prepared, self.store, progress=progress, before_click=guard)
