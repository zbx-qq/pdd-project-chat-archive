"""No live browser connections: verify the H5-to-existing-Chrome adapter calls."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pdd_tool.core import ToolError
from pdd_tool.merchant_batch import ExistingChromeMerchant


class MerchantBatchTests(unittest.TestCase):
    def setUp(self):
        self.store = MagicMock(root=Path('synthetic-test-only'))
        self.adapter = ExistingChromeMerchant(self.store, '测试店铺', ['img.pddpic.com'])
        self.adapter.browser = MagicMock(); self.adapter.raw_browser = MagicMock(); self.adapter.context = MagicMock()
        self.adapter.window = MagicMock(); self.adapter.window.adopt.side_effect = lambda page: page
        self.adapter.context.new_page.return_value.url = 'https://mms.pinduoduo.com/goods/goods_list'
        self.prepared = {'goods_id': '999001', 'missing_asset_urls': [], 'product': {'title': '修改稿'}}
        self.progress, self.guard = MagicMock(), MagicMock()

    def test_connects_existing_chrome_and_disconnects_without_closing_it(self):
        with patch('pdd_tool.merchant_batch.connected_browser') as connect:
            browser = connect.return_value.__enter__.return_value
            page = MagicMock(url='https://mms.pinduoduo.com/goods/goods_list')
            browser.contexts = [MagicMock(pages=[page])]
            with ExistingChromeMerchant(self.store, '测试店铺', []) as adapter:
                self.assertIs(adapter.raw_browser, browser)
                self.assertEqual(len(adapter.browser.contexts), 1)
                self.assertIs(adapter.context.owner.raw_context, browser.contexts[0])
            connect.assert_called_once_with('chrome')
            browser.close.assert_not_called()

    def test_fill_uses_edited_product_and_never_save_function(self):
        with patch('pdd_tool.merchant_batch.prepare_product', return_value=self.prepared) as prepare, \
             patch('merchant_step1.run_step', return_value={'status': 'filled'}) as fill, \
             patch('pdd_tool.merchant_batch.save_current_draft') as save, \
             patch('pdd_tool.merchant_batch.download_assets') as download:
            self.adapter.perform('fill', {'goods_id': '999001'}, progress=self.progress, guard=self.guard)
        self.assertTrue(all(call.kwargs['edited'] for call in prepare.call_args_list))
        self.assertIs(fill.call_args.args[1], self.prepared)
        self.assertIs(fill.call_args.kwargs['list_page'], self.adapter.context.new_page.return_value)
        save.assert_not_called(); download.assert_not_called()

    def test_disconnected_browser_stops_before_fill_save_or_verify(self):
        self.adapter.raw_browser.is_connected.return_value=False
        with patch('merchant_step1.run_step') as fill, \
             patch('pdd_tool.merchant_batch.save_current_draft') as save, \
             patch('pdd_tool.merchant_batch.verify_browser_draft') as verify:
            for mode in ['fill','check','save','verify']:
                with self.subTest(mode=mode),self.assertRaises(ToolError) as error:
                    self.adapter.perform(mode,{'goods_id':'999001'},progress=self.progress,guard=self.guard)
                self.assertEqual(error.exception.code,'CDP_CONNECTION_FAILED')
            fill.assert_not_called();save.assert_not_called();verify.assert_not_called()

    def test_missing_assets_download_before_strict_preparation(self):
        missing = {**self.prepared, 'missing_asset_urls': ['https://img.pddpic.com/test.png']}
        with patch('pdd_tool.merchant_batch.prepare_product', side_effect=[missing, self.prepared]), \
             patch('pdd_tool.merchant_batch.download_assets') as download, patch('merchant_step1.run_step'):
            self.adapter.perform('fill', {'goods_id': '999001'}, progress=self.progress, guard=self.guard)
        download.assert_called_once_with(self.store, '999001', ['img.pddpic.com'])

    def test_check_only_does_not_download_fill_or_save(self):
        with patch('pdd_tool.merchant_batch.prepare_product', return_value=self.prepared), \
             patch('pdd_tool.merchant_batch.find_filled_form') as find, \
             patch('pdd_tool.merchant_batch.preflight') as check, \
             patch('pdd_tool.merchant_batch.download_assets') as download, \
             patch('pdd_tool.merchant_batch.save_current_draft') as save, patch('merchant_step1.run_step') as fill:
            self.adapter.perform('check', {'goods_id': '999001'}, progress=self.progress, guard=self.guard)
        check.assert_called_once_with(find.return_value, self.prepared, self.store)
        download.assert_not_called(); save.assert_not_called(); fill.assert_not_called()

    def test_save_fills_only_when_form_is_missing_and_checks_revision_before_click(self):
        page = MagicMock()
        with patch('pdd_tool.merchant_batch.prepare_product', return_value=self.prepared), \
             patch('pdd_tool.merchant_batch.find_filled_form', side_effect=[ToolError('ATTRIBUTE_FORM_NOT_FOUND', 'missing'), page]), \
             patch('merchant_step1.run_step') as fill, patch('pdd_tool.merchant_batch.save_current_draft') as save:
            self.adapter.perform('save', {'goods_id': '999001'}, progress=self.progress, guard=self.guard)
        fill.assert_called_once()
        self.assertIs(save.call_args.args[0], page)
        self.assertIs(save.call_args.kwargs['before_click'], self.guard)

    def test_ambiguous_form_does_not_fill_another_one_or_save(self):
        with patch('pdd_tool.merchant_batch.prepare_product', return_value=self.prepared), \
             patch('pdd_tool.merchant_batch.find_filled_form', side_effect=ToolError('ATTRIBUTE_FORM_AMBIGUOUS', 'ambiguous')), \
             patch('merchant_step1.run_step') as fill, patch('pdd_tool.merchant_batch.save_current_draft') as save, \
             self.assertRaises(ToolError):
            self.adapter.perform('save', {'goods_id': '999001'}, progress=self.progress, guard=self.guard)
        fill.assert_not_called(); save.assert_not_called()

    def test_verify_uses_saved_record_not_current_edits(self):
        with patch('pdd_tool.merchant_batch.prepare_product') as prepare, \
             patch('pdd_tool.merchant_batch.verify_browser_draft') as verify, \
             patch('pdd_tool.merchant_batch.save_current_draft') as save:
            self.adapter.perform('verify', {'goods_id': '999001', 'local_draft_id': 17}, progress=self.progress, guard=self.guard)
        verify.assert_called_once_with(self.adapter.context, self.store, 17)
        prepare.assert_not_called(); save.assert_not_called()
