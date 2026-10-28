"""User-run draft preflight/save/reopen flow; never publishes a product.

The CLI defaults to a read-only preflight. Actual saving is a separate explicit
mode. Reopen links must be read from the real draft box, never constructed from
the source product ID or inferred from a success toast.
"""
from __future__ import annotations

import re
import json
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urljoin, urlsplit

from .browser import check_block
from .core import ToolError, digest, now, write_json
from .merchant_adapter import window_snapshot
from .merchant_attributes import selected_values, value_key
from .merchant_fill import fill_sku_table, form_item, verify_filled_images
from .merchant_review import review_plan
from .merchant_spec_images import image_container, image_mapping, IMAGE_STATE, loaded_images, verify_spec_images


GOODS_LIST = 'https://mms.pinduoduo.com/goods/goods_list?msfrom=mms_sidenav&activeKeyNew=key_7'
HOST = 'mms.pinduoduo.com'


def merchant_url(url):
    try:
        p = urlsplit(url)
        return p.scheme == 'https' and p.hostname == HOST and p.port in (None, 443) and not p.username and not p.password
    except ValueError:
        return False


def require_store(page, prepared):
    if not merchant_url(page.url):
        raise ToolError('DRAFT_PAGE_REQUIRED', '当前页面不是商家后台，已停止。')
    store = page.get_by_text(prepared['expected_store'], exact=True)
    if not any(store.nth(i).is_visible() for i in range(store.count())):
        raise ToolError('DRAFT_STORE_MISMATCH', '当前页面未显示目标店铺名称，已停止。')


def browser_store_key(prepared):
    # Local deduplication key, explicitly not an official merchant ID.
    return 'browser-shop-name:' + prepared['expected_store']


def check_attempt(store, prepared):
    row = store.db.execute('SELECT id,state FROM drafts WHERE store_id=? AND goods_id=?',
                           (browser_store_key(prepared), prepared['goods_id'])).fetchone()
    if row:
        raise ToolError('DUPLICATE_DRAFT', f'已有草稿尝试#{row["id"]}，状态{row["state"]}；本次不会再次保存。')


def checked_label(item):
    labels = item.locator('label:has(input[type="radio"]:checked)')
    if labels.count() != 1:
        raise ToolError('DRAFT_SETTING_UNREADABLE', '没有唯一选中的服务设置。')
    return labels.inner_text().strip()


IMAGE_IDENTITIES = r'''root=>[root,...root.querySelectorAll('img,[style]')].flatMap(el=>{
  const urls=[];if(el.tagName==='IMG'&&el.src)urls.push(el.src);
  const bg=getComputedStyle(el).backgroundImage;
  for(const match of bg.matchAll(/url\(["']?([^"')]+)["']?\)/g))urls.push(match[1]);
  return urls.filter(url=>url.startsWith('https://'));
})'''


def field_snapshot(page, prepared):
    """Read live form properties; retain UI image identities for strict reopen comparison."""
    require_store(page, prepared)
    check_block(page)
    expected = prepared['product']
    title = page.locator('#goods_create input[placeholder^="商品标题组成"]')
    if title.count() != 1 or title.input_value() != expected['title']:
        raise ToolError('DRAFT_TITLE_MISMATCH', '当前标题与本次商品不一致，未保存。')
    dom = window_snapshot(page)
    if dom['dimensions'] != prepared['dimensions']:
        raise ToolError('DRAFT_SPEC_MISMATCH', '当前规格和原始商品不一致，未保存。')
    if not dom.get('category_path') or '手机保护套/壳' not in dom['category_path']:
        raise ToolError('DRAFT_CATEGORY_UNREADABLE', '未读到手机保护套/壳类目路径。')
    verify_filled_images(page, prepared)
    images = verify_spec_images(page, prepared, timeout_seconds=3)
    issues = []
    if not images['preview_verified']:
        issues.append(images['reason'])
    plan = review_plan(prepared)
    attributes = {}
    for name, value in plan['attributes'].items():
        values = value if isinstance(value, list) else [value]
        try:
            item = form_item(page, name)
            fields = item.locator('input[data-testid="beast-core-select-htmlInput"]')
            if fields.evaluate_all('els=>els.some(el=>el===document.activeElement)'):
                raise ToolError('DRAFT_ATTRIBUTE_EDITING', f'{name}仍在输入状态，不能把搜索词当作已选值。')
            actual = selected_values(item, name == '适用型号' or len(values) > 1)
            attributes[name] = actual
            if {value_key(v, name) for v in actual} != {value_key(v, name) for v in values}:
                issues.append(f'{name}未匹配：预期{values}，当前{actual}')
        except ToolError as error:
            issues.append(str(error))
    if issues:
        raise ToolError('DRAFT_FIELDS_PENDING', '；'.join(issues))
    skus = fill_sku_table(page, prepared, verify_only=True)
    main = form_item(page, '商品轮播图').locator('[class*="MaterialModalButton_v2_imageBox__"]')
    detail = page.locator('#goods_create #detail_pic img[data-tracking-click-viewid="el_preview_business_details"]')
    main_ids = []
    for i in range(main.count()):
        urls = list(dict.fromkeys(main.nth(i).evaluate(IMAGE_IDENTITIES)))
        if len(urls) != 1:
            raise ToolError('DRAFT_IMAGE_IDENTITY_MISSING', '主图没有唯一的实际图片地址，不能只凭张数核验。')
        main_ids.append(urls[0])
    detail_ids = detail.evaluate_all('els=>els.map(el=>el.currentSrc||el.src)')
    if len(main_ids) != len(prepared['main_urls']) or len(detail_ids) != len(prepared['detail_urls']):
        raise ToolError('DRAFT_IMAGE_IDENTITY_MISSING', '实际图片地址数量与计划不一致。')
    if any(not url.startswith('https://') for url in detail_ids):
        raise ToolError('DRAFT_IMAGE_STILL_LOCAL', '详情图仍有本地预览地址，未确认远端上传完成。')
    sku_images = {}
    for value in image_mapping(prepared):
        loaded = loaded_images(image_container(page, value).evaluate(IMAGE_STATE))
        if len(loaded) != 1 or not loaded[0]['src'].startswith('https://'):
            raise ToolError('DRAFT_IMAGE_STILL_LOCAL', f'规格“{value}”尚未显示唯一远端图片，不能将本地预览当成上传完成。')
        sku_images[value] = loaded[0]['src']
    ref = form_item(page, '商品参考价').locator('input[type="text"],input[type="number"]')
    try:
        cents = Decimal(ref.input_value()) * 100 if ref.count() == 1 else Decimal('NaN')
        reference = int(cents) if cents.is_finite() and cents == cents.to_integral_value() else None
    except InvalidOperation:
        reference = None
    if reference != plan['reference_price_cents']:
        raise ToolError('DRAFT_REFERENCE_MISMATCH', '商品参考价与本轮拟定值不一致。')
    dispatch = checked_label(form_item(page, '承诺发货时间'))
    if dispatch != plan['dispatch_label']:
        raise ToolError('DRAFT_DISPATCH_MISMATCH', '发货时间与本轮拟定值不一致。')
    shipping = checked_label(page.locator('#goods_create [id="service.is_default_template_id"]'))
    if not shipping or shipping in ('其他模板', '同城配送'):
        raise ToolError('DRAFT_SHIPPING_UNREADABLE', '尚未确认具体运费模板。')
    return {'title': title.input_value(), 'category_path': dom['category_path'],
            'dimensions': dom['dimensions'], 'attributes': attributes,
            'additional_attributes': {row['name']: row['values'] or [] for row in dom['attributes']
                                      if row['name'] not in attributes},
            'main_images': main_ids, 'detail_images': detail_ids, 'sku_images': sku_images,
            'sku_readback_count': skus['readback_count'], 'reference_price_cents': reference,
            'dispatch_label': dispatch, 'shipping_label': shipping}


def preflight(page, prepared, store):
    """No product field writes, no save button clicks, no reservation records."""
    report = {'status': 'draft_precheck_blocked', 'goods_id': prepared['goods_id'],
              'store_name': prepared['expected_store'], 'draft_saved': False,
              'publish_clicked': False, 'checked_at': now(), 'problems': []}
    try:
        check_attempt(store, prepared)
        if page.locator('.goods-id-wrap').count():
            raise ToolError('DRAFT_NEW_FORM_REQUIRED', '保存入口只接受本次新建商品页，不修改已有商品。')
        report['snapshot'] = field_snapshot(page, prepared)
        report['snapshot_hash'] = digest(report['snapshot'])
        report['status'] = 'ready_for_draft_save'
    except ToolError as error:
        report['problems'].append({'code': error.code, 'message': str(error)})
    return report


def query_draft_box(page, prepared):
    require_store(page, prepared)
    check_block(page)
    tab = page.locator('[data-testid="beast-core-tab-itemLabel-wrapper"][data-tracking-click-viewid="draftbox"]')
    if tab.count() != 1:
        raise ToolError('DRAFT_BOX_UNREADABLE', '未找到唯一草稿箱标签。')
    if not re.search(r'(?:^|\s)TAB_active_', tab.get_attribute('class') or ''):
        tab.click(timeout=5000)
    form = page.locator('.draft-container form')
    form.wait_for(state='visible', timeout=10000)
    field = form.locator('[label="商品名称"]').locator('xpath=..').locator('input')
    if field.count() != 1:
        raise ToolError('DRAFT_SEARCH_UNREADABLE', '草稿箱商品名称筛选框不唯一。')
    field.fill(prepared['product']['title'])
    query = form.get_by_role('button', name='查询', exact=True)
    if query.count() != 1:
        raise ToolError('DRAFT_SEARCH_UNREADABLE', '草稿箱查询按钮不唯一。')
    query.click(timeout=5000)
    # Allow the query result to settle. Subsequent checks still require an
    # explicit empty state or an exact matching row; absence alone is not proof.
    page.wait_for_timeout(800)


def draft_rows(page, prepared):
    area = page.locator('.draft-container')
    if area.count() != 1:
        raise ToolError('DRAFT_BOX_UNREADABLE', '草稿列表区域不唯一。')
    title = page.get_by_text(prepared['product']['title'], exact=True)
    return area.locator('tbody tr').filter(has=title)


def draft_link(page, prepared):
    rows = draft_rows(page, prepared)
    if rows.count() != 1:
        raise ToolError('DRAFT_ROW_UNCONFIRMED', '未找到唯一同名草稿，不能猜测哪条是本次保存结果。')
    links = rows.locator('a[href]').filter(has_text=re.compile(r'^\s*(?:编辑|编辑草稿|继续编辑)\s*$'))
    if links.count() != 1:
        raise ToolError('DRAFT_REOPEN_LINK_MISSING', '草稿记录没有唯一可读取的编辑链接，需要该行页面代码继续适配。')
    url = urljoin(page.url, links.get_attribute('href') or '')
    if not merchant_url(url) or urlsplit(url).path.rstrip('/') != '/goods/goods_add/index':
        raise ToolError('DRAFT_REOPEN_URL_UNVERIFIED', '实际草稿编辑链接不是已适配的商家商品表单地址。')
    query = parse_qs(urlsplit(url).query)
    for key in ('draft_id', 'commit_id', 'goods_id'):
        values = query.get(key, [])
        if len(values) == 1 and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', values[0]):
            return {'url': url, 'remote_id': values[0], 'remote_id_field': key}
    raise ToolError('DRAFT_REMOTE_ID_MISSING', '草稿实际链接没有已识别的唯一记录ID，未推断保存成功。')


def navigate_list(page, prepared):
    response = page.goto(GOODS_LIST, wait_until='domcontentloaded', timeout=30000)
    if response and response.status in (401, 403, 429):
        raise ToolError('DRAFT_LIST_ACCESS_STOPPED', '草稿列表返回登录或访问限制，已停止。')
    query_draft_box(page, prepared)


def save_current_draft(page, prepared, store, progress=None, *, timeout_seconds=20, before_click=None):
    """Explicit user-run save mode: one click, durable lock, real fresh-page readback."""
    check_attempt(store, prepared)
    listing = page.context.new_page()
    navigate_list(listing, prepared)
    if draft_rows(listing, prepared).count():
        raise ToolError('DRAFT_TITLE_ALREADY_EXISTS', '草稿箱已有同名记录，未重复保存。')
    empty = listing.locator('.draft-container').get_by_text('暂无相关草稿', exact=True)
    if empty.count() != 1 or not empty.is_visible():
        raise ToolError('DRAFT_BASELINE_UNCONFIRMED', '未确认筛选后的草稿箱为空，未保存。')
    page.bring_to_front()
    before = preflight(page, prepared, store)
    if before['problems']:
        raise ToolError('DRAFT_PRECHECK_BLOCKED', '；'.join(p['message'] for p in before['problems']))
    button = page.get_by_role('button', name='保存草稿', exact=True)
    if button.count() != 1 or not button.is_enabled():
        raise ToolError('DRAFT_SAVE_BUTTON_UNAVAILABLE', '没有唯一可用的保存草稿按钮。')
    payload = {'version': 1, 'adapter': 'merchant-browser-draft-v1',
               'store_id': browser_store_key(prepared), 'store_identity_kind': 'visible_shop_name',
               'store_name': prepared['expected_store'], 'goods_id': prepared['goods_id'],
               'product': prepared['product'], 'snapshot': before['snapshot'],
               'rights': store.require_rights(prepared['goods_id'])}
    if payload['rights']['store_name'] != prepared['expected_store']:
        raise ToolError('DRAFT_RIGHTS_MISMATCH', '素材授权记录不匹配目标店铺。')
    if before_click:
        before_click()
    local_id = store.reserve_draft(payload)
    report = {'status': 'reserved', 'local_draft_id': local_id, 'goods_id': prepared['goods_id'],
              'save_click_dispatched': False, 'draft_saved': False, 'publish_clicked': False,
              'verified': False, 'checked_at': now()}

    def update(status):
        report.update(status=status, checked_at=now())
        write_json(store.root / 'merchant-draft' / f'{local_id}.json', report)
        if progress:
            progress(dict(report))

    try:
        store.draft_state(local_id, 'submitting')
        report['save_click_dispatched'] = True  # before click: timeout may still mean saved
        update('submitting')
        button.click(timeout=10000)  # deliberately never retried
        print('已点击一次保存草稿，正在草稿箱查找结果；不点击上架。', flush=True)
        deadline = time.monotonic() + timeout_seconds
        link = None
        while time.monotonic() < deadline:
            navigate_list(listing, prepared)
            if draft_rows(listing, prepared).count():
                link = draft_link(listing, prepared)
                break
            listing.wait_for_timeout(1000)
        if link is None:
            raise ToolError('DRAFT_RESULT_UNKNOWN', '未在草稿箱确认到本次记录，不会再次点击保存。')
        store.draft_state(local_id, 'saved_unverified', link['remote_id'], link['url'])
        report.update(draft_saved=True, **link)
        update('saved_unverified')
        reopened = page.context.new_page()
        response = reopened.goto(link['url'], wait_until='domcontentloaded', timeout=30000)
        if response and response.status in (401, 403, 429):
            raise ToolError('DRAFT_REOPEN_ACCESS_STOPPED', '重新打开草稿时遇到登录或访问限制。')
        if reopened.url != link['url']:
            raise ToolError('DRAFT_REOPEN_IDENTITY_CHANGED', '重新打开时草稿地址发生变化，未把其他页面当作当前草稿。')
        reopened.locator('#goods_create input[placeholder^="商品标题组成"]').wait_for(state='visible', timeout=15000)
        actual = field_snapshot(reopened, prepared)
        differences = {name: {'expected': value, 'actual': actual.get(name)}
                       for name, value in before['snapshot'].items() if value != actual.get(name)}
        report.update(verified=not differences, differences=differences, actual=actual)
        state = 'verified' if not differences else 'verification_failed'
        store.draft_state(local_id, state)
        update(state)
        return report
    except Exception as error:
        row = store.db.execute('SELECT state FROM drafts WHERE id=?', (local_id,)).fetchone()
        state = 'outcome_unknown' if row['state'] == 'submitting' else row['state']
        store.draft_state(local_id, state, error=getattr(error, 'code', type(error).__name__))
        report.update(error_code=getattr(error, 'code', type(error).__name__), error_message=str(error))
        update(state)
        raise ToolError(report['error_code'], f'草稿尝试#{local_id}停在{state}：{error}；禁止重复保存。') from error


def verify_browser_draft(context, store, local_id):
    """Read an already recorded browser draft; never call the save path."""
    row = store.db.execute('SELECT * FROM drafts WHERE id=?', (local_id,)).fetchone()
    if not row or not row['remote_url'] or not row['remote_id']:
        raise ToolError('DRAFT_RECONCILIATION_REQUIRED', '尚无已确认的远端草稿链接，不能重新保存来代替核验。')
    payload = json.loads(row['payload_json'])
    if payload.get('adapter') != 'merchant-browser-draft-v1':
        raise ToolError('DRAFT_ADAPTER_MISMATCH', '这条记录不是当前浏览器流程生成的草稿。')
    url = row['remote_url']
    if not merchant_url(url) or urlsplit(url).path.rstrip('/') != '/goods/goods_add/index':
        raise ToolError('DRAFT_REOPEN_URL_UNVERIFIED', '记录中的草稿地址不属于已适配的商家表单。')
    ids = parse_qs(urlsplit(url).query)
    if not any(ids.get(key) == [row['remote_id']] for key in ('draft_id', 'commit_id', 'goods_id')):
        raise ToolError('DRAFT_REOPEN_IDENTITY_CHANGED', '记录中的远端ID与草稿链接不一致。')
    product = payload['product']
    prepared = {'goods_id': row['goods_id'], 'expected_store': payload['store_name'], 'product': product,
                'dimensions': payload['snapshot']['dimensions'], 'main_urls': list(dict.fromkeys(product['main_images'])),
                'detail_urls': list(dict.fromkeys(product['detail_images']))}
    page = context.new_page()
    response = page.goto(url, wait_until='domcontentloaded', timeout=30000)
    if response and response.status in (401, 403, 429):
        raise ToolError('DRAFT_REOPEN_ACCESS_STOPPED', '重新打开草稿时遇到登录或访问限制。')
    if page.url != url:
        raise ToolError('DRAFT_REOPEN_IDENTITY_CHANGED', '重新打开后的地址与草稿记录不一致。')
    page.bring_to_front()
    page.locator('#goods_create input[placeholder^="商品标题组成"]').wait_for(state='visible', timeout=15000)
    actual = field_snapshot(page, prepared)
    differences = {name: {'expected': value, 'actual': actual.get(name)}
                   for name, value in payload['snapshot'].items() if value != actual.get(name)}
    state = 'verification_failed' if differences else 'verified'
    store.draft_state(local_id, state)
    report = {'status': state, 'local_draft_id': local_id, 'goods_id': row['goods_id'],
              'verified': not differences, 'differences': differences, 'actual': actual,
              'draft_saved': True, 'save_click_dispatched': False, 'publish_clicked': False, 'checked_at': now()}
    write_json(store.root / 'merchant-draft' / f'{local_id}-recheck.json', report)
    return report
