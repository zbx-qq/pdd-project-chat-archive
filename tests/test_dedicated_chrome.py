import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from pdd_tool.core import ToolError
from pdd_tool.dedicated_chrome import DedicatedChrome
from pdd_tool.web_service import WebService


class DedicatedChromeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.chrome = DedicatedChrome(self.root)

    def test_missing_or_malformed_advertisement_is_not_a_connection(self):
        for content in ['', '0\n/devtools/browser/id', '99999\n/devtools/browser/id', '12345\nhttps://example.com/']:
            self.chrome.profile.mkdir(exist_ok=True)
            (self.chrome.profile/'DevToolsActivePort').write_text(content)
            self.assertIsNone(self.chrome.endpoint())
        with self.assertRaises(ToolError):
            self.chrome.require_endpoint()

    def test_advertisement_must_match_unique_browser_identity(self):
        self.chrome.profile.mkdir()
        (self.chrome.profile/'DevToolsActivePort').write_text('12345\n/devtools/browser/ours')
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        with patch('pdd_tool.dedicated_chrome.urllib.request.build_opener', return_value=opener):
            for address, expected in [('ws://127.0.0.1:12345/devtools/browser/ours', 'http://127.0.0.1:12345'),
                                      ('ws://127.0.0.1:12345/devtools/browser/other', None),
                                      ('ws://evil.example:12345/devtools/browser/ours', None),
                                      ('ws://127.0.0.1:23456/devtools/browser/ours', None)]:
                response.read.return_value=json.dumps({'webSocketDebuggerUrl':address}).encode()
                self.assertEqual(self.chrome.endpoint(), expected)

    def test_click_launches_only_separate_profile_on_local_random_port(self):
        executable=self.root/'chrome.exe';executable.touch()
        with patch.object(self.chrome,'endpoint',side_effect=[None,'http://127.0.0.1:12345']), \
             patch('pdd_tool.dedicated_chrome.subprocess.Popen') as launch:
            self.assertTrue(self.chrome.open(executable)['connected'])
        command=launch.call_args.args[0]
        self.assertIn('--remote-debugging-port=0',command)
        self.assertIn('--remote-debugging-address=127.0.0.1',command)
        self.assertIn(f'--user-data-dir={self.chrome.profile}',command)
        self.assertFalse(any('disable-web-security' in item or 'no-sandbox' in item for item in command))

    def test_repeated_click_reuses_browser_without_new_process(self):
        with patch.object(self.chrome,'endpoint',return_value='http://127.0.0.1:12345'), \
             patch('pdd_tool.dedicated_chrome.subprocess.Popen') as launch:
            self.assertTrue(self.chrome.open(self.root/'unused.exe')['reused'])
            launch.assert_not_called()

    def test_admin_and_buyer_profiles_are_isolated_and_service_restart_reuses_path(self):
        self.assertNotEqual(DedicatedChrome(self.root/'admin').profile,DedicatedChrome(self.root/'buyer').profile)
        self.assertEqual(DedicatedChrome(self.root/'admin').profile,DedicatedChrome(self.root/'admin').profile)

    def test_server_close_does_not_close_browser_or_create_profile(self):
        service=WebService(self.root/'service',start_worker=False)
        profile=service.chrome.profile
        service.close()
        self.assertFalse(profile.exists())
