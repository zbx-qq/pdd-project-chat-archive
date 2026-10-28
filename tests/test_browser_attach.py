import unittest
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from pdd_tool.browser_attach import existing_product_page, open_local_chrome, select_product_page, validate_local_endpoint
from pdd_tool.core import ToolError


TARGET='https://mobile.yangkeduo.com/goods2.html?ps=test-share'


class ExistingBrowserTests(unittest.TestCase):
    def test_normal_chrome_open_has_no_temporary_profile_or_automation_flags(self):
        with tempfile.TemporaryDirectory() as root:
            executable = Path(root) / 'chrome.exe'; executable.touch()
            with patch('pdd_tool.browser_attach.subprocess.Popen') as popen:
                popen.return_value.pid = 123
                result = open_local_chrome(executable, TARGET)
        self.assertEqual(popen.call_args.args[0], [str(executable), TARGET])
        self.assertFalse(popen.call_args.kwargs['shell'])
        popen.return_value.terminate.assert_not_called()
        self.assertFalse(result['existing_browser_connected'])
        self.assertFalse(result['independent_profile_created'])

    def test_only_explicit_loopback_debug_endpoints_are_accepted(self):
        self.assertEqual(validate_local_endpoint('chrome'), 'chrome')
        self.assertEqual(validate_local_endpoint('http://127.0.0.1:9222'),'http://127.0.0.1:9222')
        for url in ['https://example.com:9222','http://127.0.0.1','http://user:secret@127.0.0.1:9222','http://127.0.0.1:9222/private','http://127.0.0.1:bad']:
            with self.subTest(url=url),self.assertRaises(ToolError):validate_local_endpoint(url)

    def test_only_matching_product_tab_is_selected_without_navigation(self):
        browser=MagicMock();wanted=MagicMock();wanted.url=TARGET
        unrelated=MagicMock();unrelated.url='https://mms.pinduoduo.com/goods/goods_list'
        browser.contexts[0].pages=[unrelated,wanted]
        browser.contexts=[browser.contexts[0]]
        self.assertIs(select_product_page(browser,TARGET),wanted)
        wanted.goto.assert_not_called();unrelated.evaluate.assert_not_called()

    def test_missing_or_duplicate_tabs_fail_without_guessing(self):
        browser=MagicMock();context=MagicMock();browser.contexts=[context];context.pages=[]
        with self.assertRaises(ToolError):select_product_page(browser,TARGET)
        page=MagicMock();page.url=TARGET;context.pages=[page,page]
        with self.assertRaises(ToolError) as error:select_product_page(browser,TARGET)
        self.assertEqual(error.exception.code,'CDP_TARGET_PAGE_AMBIGUOUS')

    def test_disconnect_never_closes_user_browser_context_or_page(self):
        with patch('playwright.sync_api.sync_playwright') as pw:
            chromium=pw.return_value.__enter__.return_value.chromium
            browser=chromium.connect_over_cdp.return_value;context=MagicMock();page=MagicMock();page.url=TARGET
            browser.contexts=[context];context.pages=[page]
            with existing_product_page('http://127.0.0.1:9222',TARGET) as found:self.assertIs(found,page)
            browser.close.assert_not_called();context.close.assert_not_called();page.close.assert_not_called()
            chromium.launch.assert_not_called()
            chromium.connect_over_cdp.assert_called_once_with('http://127.0.0.1:9222', timeout=60000, no_defaults=True)


if __name__=='__main__':unittest.main()
