"""Local rehearsal tests: synthetic products and localhost only."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

from pdd_tool.core import ToolError, write_json
from pdd_tool.local_form_test import exercise, local_page, prepare, render


class LocalFormTests(unittest.TestCase):
    def test_prepare_reads_original_product_without_editing_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'products.sqlite3'
            with closing(sqlite3.connect(database)) as db, db:
                db.execute('CREATE TABLE products(goods_id TEXT, source_json TEXT, edited_json TEXT)')
                db.execute('INSERT INTO products VALUES(?,?,?)', ('test', json.dumps({'title': '原始标题'}), json.dumps({'title': '修改标题'})))
            controls = root / 'controls.json'
            write_json(controls, {'form_controls': {'title': {'placeholder': '商品标题组成：测试', 'html_max_length': 60}}})
            before = database.read_bytes()
            self.assertEqual(prepare(root, 'test', controls)['title'], '原始标题')
            self.assertEqual(before, database.read_bytes())
            with self.assertRaises(ToolError):
                prepare(root, 'missing', controls)

    def test_external_url_is_rejected_before_any_browser_action(self):
        page = Mock()
        with self.assertRaises(ToolError) as error:
            exercise(page, 'https://mms.pinduoduo.com/', 'test')
        self.assertEqual(error.exception.code, 'LOCAL_TEST_ONLY')
        self.assertEqual(page.mock_calls, [])

    def test_visible_local_form_fills_and_reads_literal_title(self):
        from playwright.sync_api import sync_playwright
        prepared = {'goods_id': 'test', 'title': '本地 <标题> & "引号"',
                    'control': {'placeholder': '测试" onfocus="bad()', 'html_max_length': 60}}
        self.assertNotIn(b'onfocus="bad()', render(prepared))
        with local_page(prepared) as url, sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                result = exercise(page, url, prepared['title'])
                self.assertEqual(result['actual_title'], prepared['title'])
                self.assertIn('本地填写及回读通过', page.locator('#result').inner_text())
                self.assertFalse(result['remote_draft_saved'])
                self.assertFalse(result['live_validated'])
                self.assertEqual(page.locator('form,script,iframe').count(), 0)
            finally:
                browser.close()
