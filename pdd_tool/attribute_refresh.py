"""User-run parameter refresh in the original Chrome; no merchant navigation."""
from __future__ import annotations

from pathlib import Path
from contextlib import closing

from .browser import check_block
from .browser_attach import select_product_page
from .core import Store, ToolError, canonical, write_json
from .product_attributes import merge_attributes
from .product_session import READ_PRODUCT_STATE, normalize_product_state


def refresh_attributes(browser, data, goods_id):
    directory = Path(data) / 'collected' / goods_id
    report = {'goods_id': goods_id, 'status': 'not_captured', 'attributes': []}
    owned = False
    page = None
    try:
        try:
            page = select_product_page(browser, canonical(goods_id))
        except ToolError as error:
            if error.code != 'CDP_TARGET_PAGE_NOT_FOUND':
                raise
            contexts = [c for c in browser.contexts if any(p.url.startswith('https://mobile.yangkeduo.com/') for p in c.pages)]
            if not contexts and len(browser.contexts) == 1:
                contexts = list(browser.contexts)
            if len(contexts) != 1:
                raise ToolError('ATTRIBUTE_CONTEXT_AMBIGUOUS', '无法确定唯一的原Chrome商品会话，未新建独立浏览器。')
            page = contexts[0].new_page()
            owned = True
            response = page.goto(canonical(goods_id), wait_until='domcontentloaded', timeout=20000)
            if response and response.status in {401, 403, 429}:
                raise ToolError('ATTRIBUTE_ACCESS_STOPPED', '商品页要求登录或拒绝读取，没有重试或转用其他接口。')
        check_block(page)
        state = page.evaluate(READ_PRODUCT_STATE)
        product = normalize_product_state(state, goods_id)
        attributes = product.get('attributes') or []
        report.update(status='captured' if attributes else 'not_found', attributes=attributes,
                      capture=product.get('attribute_capture'))
        with closing(Store(data)) as store:
            if merge_attributes(store, goods_id, attributes, product.get('attribute_capture')):
                # Export the merged record, not a newly captured price/image
                # snapshot, so this refresh changes attributes only.
                write_json(directory / 'product.json', store.product(goods_id))
        print(f'原商品属性补采：取得{len(attributes)}项。' if attributes else
              '原商品属性补采：当前页面没有读到可识别参数，保留已有资料并记录待补项。', flush=True)
    except Exception as error:
        report.update(status='not_captured', code=getattr(error, 'code', type(error).__name__), message=str(error))
        print(f'原商品属性尚未补采：{error}；保留原商品资料。', flush=True)
    finally:
        write_json(directory / 'attribute-capture.json', report)
        if owned and page is not None:
            page.close()
    return report
