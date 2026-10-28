"""Browser lifecycle contract; no platform navigation or credential reading."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pdd_tool.browser import launch_options, session
from pdd_tool.core import Store, ToolError


class LocalBrowserLaunchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(self.temp.name)
        self.exe = Path(self.temp.name) / 'chrome.exe'
        self.exe.write_bytes(b'not executed; mock file for path validation')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_launches_explicit_binary_without_persistent_profile_or_custom_flags(self):
        with patch('playwright.sync_api.sync_playwright') as playwright:
            chromium = playwright.return_value.__enter__.return_value.chromium
            browser = chromium.launch.return_value
            with session(self.store, {'browser_executable': str(self.exe)}) as context:
                self.assertIs(context, browser.new_context.return_value)
            chromium.launch.assert_called_once_with(headless=False, executable_path=str(self.exe))
            chromium.launch_persistent_context.assert_not_called()
            browser.close.assert_called_once()

    def test_reuses_only_project_state_file_and_saves_it_locally(self):
        state = Path(self.temp.name) / 'browser-session-state.json'
        state.write_text(json.dumps({'cookies':[],'origins':[]}),encoding='utf-8')
        with patch('playwright.sync_api.sync_playwright') as playwright:
            browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value
            with session(self.store, {'browser_executable':str(self.exe)}) as context:
                self.assertEqual(browser.new_context.call_args.kwargs['storage_state'],str(state))
            context.storage_state.assert_called_once_with(path=str(state))

    def test_missing_explicit_executable_does_not_fall_back(self):
        with self.assertRaises(ToolError) as error:
            launch_options({'browser_executable': str(self.exe.with_name('missing.exe'))})
        self.assertEqual(error.exception.code,'BROWSER_EXECUTABLE_MISSING')

    def test_browser_closes_when_read_fails_and_state_error_does_not_mask_it(self):
        with patch('playwright.sync_api.sync_playwright') as playwright:
            browser = playwright.return_value.__enter__.return_value.chromium.launch.return_value
            context = browser.new_context.return_value
            context.storage_state.side_effect = RuntimeError('synthetic state-save failure')
            with self.assertRaisesRegex(ValueError,'original failure'):
                with session(self.store, {'browser_executable':str(self.exe)}):
                    raise ValueError('original failure')
            context.close.assert_called_once();browser.close.assert_called_once()


if __name__ == '__main__':unittest.main()
