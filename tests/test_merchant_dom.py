"""Synthetic DOM tests. No platform requests or invented collected products."""
import unittest

from pdd_tool.core import ToolError
from pdd_tool.merchant_dom import read_snapshot


HEADERS = ["款式", "型号", "当前库存", "库存增减", "改后库存", "拼单价(元)", "单买价(元)", "预览图", "规格编码", "状态"]


def dimensions():
    return '''<input placeholder="商品标题组成：测试" value="测试标题">
    <input placeholder="规格类型1" value="款式">
    <input placeholder="请输入规格名称" value="A"><input placeholder="请输入规格名称" value="B">
    <input placeholder="规格类型2" value="型号">
    <input placeholder="请输入规格名称" value="M1"><input placeholder="请输入规格名称" value="M2">'''


def row(style="A", model="M1", rowspan=1):
    style_cell = f'<td rowspan="{rowspan}">{style}</td>' if style else ""
    return f'''<tr>{style_cell}<td>{model}</td><td>0</td><td><input type="text" value=""></td>
      <td><input type="text" value="0"></td><td><input type="text" value="8.99"></td>
      <td><input type="text" value="9.99"></td>
      <td><div style='background-image:url("https://images.example/sku.png")'></div></td>
      <td><input type="text" value=""></td><td>已启用</td></tr>'''


def snapshot(rows):
    return '<body>' + dimensions() + '<table><thead><tr>' + ''.join(f'<th>{h}</th>' for h in HEADERS) + '</tr></thead><tbody>' + rows + '</tbody></table><button>保存草稿</button></body>'


class MerchantDOMTests(unittest.TestCase):
    def test_rowspan_and_dual_prices_preserve_zero_stock(self):
        result = read_snapshot(snapshot(row(rowspan=2) + row(style="", model="M2")))
        self.assertEqual(result["skus"][1]["specs"], {"款式": "A", "型号": "M2"})
        self.assertEqual(result["skus"][1]["stock"], 0)
        self.assertEqual(result["skus"][1]["group_price_cents"], 899)
        self.assertEqual(result["skus"][1]["single_price_cents"], 999)
        self.assertEqual(result["skus"][1]["image_url"], "https://images.example/sku.png")
        self.assertEqual(result["sku_coverage"]["missing_count"], 2)
        self.assertFalse(result["submission_allowed"])

    def test_complete_only_when_every_real_combination_is_present(self):
        result = read_snapshot(snapshot(''.join(row(s, m) for s in ("B", "A") for m in ("M2", "M1"))))
        self.assertTrue(result["sku_coverage"]["complete"])
        self.assertEqual(result["sku_coverage"]["read_count"], 4)

    def test_virtual_window_without_merged_cell_does_not_guess_style(self):
        result = read_snapshot(snapshot(row(style="", model="M2")))
        self.assertEqual(result["skus"], [])
        self.assertEqual(result["unresolved_rendered_rows"], 1)

    def test_empty_prices_and_stock_are_missing_not_defaults(self):
        html = snapshot(row()).replace('value="0"', 'value=""').replace('value="8.99"', 'value=""')
        result = read_snapshot(html)
        self.assertIsNone(result["skus"][0]["stock"])
        self.assertIsNone(result["skus"][0]["group_price_cents"])

    def test_conflicting_duplicate_sku_is_rejected(self):
        with self.assertRaises(ToolError) as error:
            read_snapshot(snapshot(row() + row().replace('value="8.99"', 'value="7.99"')))
        self.assertEqual(error.exception.code, "MERCHANT_SKU_CONFLICT")

    def test_existing_product_identity_and_attribute_label_mapping(self):
        html = snapshot(row()).replace('<body>', '''<body><div class="goods-id-wrap">商品ID: 123456</div>
          <div class="property-item">
            <div class="Form_item_5-194-0"><label class="Form_itemLabelContent_5-194-0">重要保护套质地</label><input value="硅胶"></div>
            <div class="Form_item_5-194-0"><label class="Form_itemLabelContent_5-194-0">重要款式</label><input value="全包式"></div>
          </div>''')
        result = read_snapshot(html)
        self.assertEqual(result["page_mode"], "existing_product_edit")
        self.assertEqual(result["goods_id"], "123456")
        self.assertEqual(result["attributes"], [{"id": None, "name": "保护套质地", "values": ["硅胶"]},
                                                {"id": None, "name": "款式", "values": ["全包式"]}])

    def test_attribute_placeholder_is_missing_and_multi_values_stay_separate(self):
        html = snapshot(row()).replace('<body>', '''<body><div class="property-item">
          <div class="Form_item_5-194-0"><label class="Form_itemLabelContent_5-194-0">品牌</label>
            <div class="ST_selectValueSingle_5-194-0">请输入品牌名称搜索<input placeholder="请输入品牌名称搜索" value=""></div></div>
          <div class="Form_item_5-194-0"><label class="Form_itemLabelContent_5-194-0">流行元素</label>
            <span data-testid="beast-core-tagGroup-tag">透明</span><span data-testid="beast-core-tagGroup-tag">磨砂</span></div>
          </div>''')
        attributes = read_snapshot(html)['attributes']
        self.assertIsNone(attributes[0]['values'])
        self.assertEqual(attributes[1]['values'], ['透明','磨砂'])

    def test_upload_roles_use_supplied_markers_instead_of_file_order(self):
        html = '''<input placeholder="商品标题组成：测试" value="" maxlength="60">
          <input type="file" accept="video/mp4" data-tracking-click-viewid="detail_video_localfile_upload">
          <input type="file" accept="image/jpeg,image/png" multiple data-tracking-click-viewid="detail_img_localfile_upload">
          <input type="file" accept="image/jpeg,image/png" data-tracking-click-viewid="white_bg_img_localfile_upload">
          <input type="file" accept="image/jpeg,image/png" multiple data-tracking-click-viewid="carousel_img_localfile_upload">
          <input type="file" accept="image/jpeg,image/png" data-tracking-click-viewid="upload_image_label">
          <input type="file" accept="video/mp4" data-tracking-click-viewid="carousel_img_localfile_upload">'''
        controls = read_snapshot(html)['form_controls']
        self.assertEqual(controls['title']['html_max_length'], 60)
        self.assertEqual([item['role'] for item in controls['uploads']],
                         ['video', 'detail_images', 'white_background_images', 'main_images', 'unknown_images', 'video'])
        self.assertTrue(controls['uploads'][1]['multiple'])
        self.assertFalse(controls['live_validated'])

    def test_missing_upload_metadata_and_title_limit_are_not_guessed(self):
        controls = read_snapshot('<input type="file"><input placeholder="商品标题组成：测试" value="" maxlength="invalid">')['form_controls']
        self.assertEqual(controls['uploads'][0]['role'], 'unknown')
        self.assertEqual(controls['uploads'][0]['accept'], [])
        self.assertIsNone(controls['title']['html_max_length'])


if __name__ == "__main__":
    unittest.main()
