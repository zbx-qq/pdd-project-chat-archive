"""Fill only attributes on the already completed new-product form."""
from __future__ import annotations

from urllib.parse import urlsplit

from .core import ToolError, now
from .merchant_fill import fill_sku_table, form_item, verify_filled_images
from .merchant_review import fill_product_attributes
from .merchant_spec_images import verify_spec_images


def find_filled_form(browser, prepared, *, prefer_active=True):
    matches = []
    for context in browser.contexts:
        for page in context.pages:
            url = urlsplit(page.url)
            if (url.scheme != 'https' or url.hostname != 'mms.pinduoduo.com' or url.port not in (None,443)
                    or url.username or url.password or url.path.rstrip('/') != '/goods/goods_add/index'):
                continue
            if page.locator('.goods-id-wrap').count():
                continue
            store = page.get_by_text(prepared['expected_store'], exact=True)
            if not any(store.nth(i).is_visible() for i in range(store.count())):
                continue
            title = page.locator('#goods_create input[placeholder^="商品标题组成"]')
            if title.count() == 1 and title.input_value() == prepared['product']['title']:
                matches.append(page)
    active = [page for page in matches if page.evaluate('document.visibilityState') == 'visible']
    if prefer_active and len(active) == 1:
        matches = active
    if len(matches) != 1:
        raise ToolError('ATTRIBUTE_FORM_NOT_FOUND' if not matches else 'ATTRIBUTE_FORM_AMBIGUOUS',
                        '没有唯一匹配这条商品及目标店铺的已填写新建页；未操作其他商品。')
    return matches[0]


def run_attribute_step(browser, prepared, progress=None):
    page = find_filled_form(browser, prepared)
    page.bring_to_front()
    report = {'status': 'checking_attributes', 'goods_id': prepared['goods_id'],
              'draft_saved': False, 'publish_clicked': False, 'product_fields_filled': True,
              'all_required_fields_complete': False, 'completed': {}, 'pending': [], 'checked_at': now()}

    def update(stage):
        report['current_stage'] = stage
        report['checked_at'] = now()
        if progress:
            progress(report)

    try:
        update('check_existing_form')
        report['completed']['images_before'] = verify_filled_images(page, prepared)
        print('只补属性：先只读核对现有155条SKU，不重新填价格、库存或图片。', flush=True)
        report['completed']['skus_before'] = fill_sku_table(page, prepared, verify_only=True)
        update('attributes')
        result = fill_product_attributes(page, prepared, form_item)
        report['completed']['attributes'] = result
        report['pending'] = list(result['pending'])
        update('check_after_attributes')
        report['completed']['skus_after'] = fill_sku_table(page, prepared, verify_only=True)
        report['completed']['images_after'] = verify_filled_images(page, prepared)
        update('check_spec_images')
        images = verify_spec_images(page, prepared, timeout_seconds=5)
        report['completed']['sku_images'] = images
        if not images['preview_verified']:
            report['pending'].append(images['reason'])
        success = all(r['status'] == 'selected' for r in result['attribute_results'].values()) and len(result['filled']) == len(result['plan']['attributes'])
        report['status'] = 'attributes_filled_without_saving' if success else 'attributes_partial_without_saving'
        update('stopped_for_review')
        print('属性补填结束，现有SKU价格库存已重新核对；没有保存或上架。', flush=True)
        for pending in report['pending']:
            print('待确认：', pending, flush=True)
        return report
    except Exception as error:
        report.update(status='attributes_stopped_without_saving', error_message=str(error),
                      error_code=getattr(error, 'code', type(error).__name__))
        update(report['current_stage'])
        raise
