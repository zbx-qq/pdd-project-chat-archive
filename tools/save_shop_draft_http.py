r"""Assemble the current product and save ONE real merchant draft by HTTP.

Direct run: .\.venv\Scripts\python.exe tools\save_shop_draft_http.py
Keep the source product and a new-product merchant editor open in normal Chrome.
One browser connection, no cookie export, no publishing, no post-save readback.
The native serializer adapter targets the merchant frontend observed 2026-11-02;
an incompatible frontend fails before sending the draft write.
"""
from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pdd_tool.browser_attach import connected_browser
from pdd_tool.product_session import READ_PRODUCT_STATE, normalize_product_state
from pdd_tool.merchant_http_images import prepare_shop_images, product_image_urls, validate_merchant_image


ORIGIN = 'https://mms.pinduoduo.com'
# Observed in this merchant site's own Save Draft implementation. Neither path
# submits a product for review or sale. A future site change requires rechecking.
DRAFT_PATHS = {
    '/glide/mms/goodsCommit/action/edit',
    '/glide/v2/mms/edit/commit/update',
}


def validate_source(product):
    if not product.get('title') or not product.get('category_id'):
        raise ValueError('没有取得真实商品标题或类目。')
    if not product.get('main_images') or len(product['main_images']) > 10 or not product.get('detail_images'):
        raise ValueError('商品主图或详情图不完整，未保存。')
    skus = product.get('skus')
    if not isinstance(skus, list) or not skus:
        raise ValueError('没有取得真实SKU，未保存。')
    dimensions = set(skus[0].get('specs') or {})
    if not 1 <= len(dimensions) <= 2:
        raise ValueError('仅适配一至两个规格维度，未保存。')
    for sku in skus:
        if set(sku.get('specs') or {}) != dimensions or not sku.get('image_url'):
            raise ValueError('SKU规格或图片不完整，未保存。')
        for key in ['group_price_cents', 'single_price_cents']:
            if type(sku.get(key)) is not int or sku[key] <= 0:
                raise ValueError('SKU拼单价或单买价缺失，未保存。')
        if type(sku.get('stock')) is not int or sku['stock'] < 0:
            raise ValueError('SKU库存缺失，未保存。')
        for name in dimensions:
            ids = (sku.get('source_spec_ids') or {}).get(name, {})
            if not ids.get('key_id') or not ids.get('value_id'):
                raise ValueError('缺少平台原始规格编号，未猜测填写。')


def acquire_native_runtime(page):
    """Read the existing form's webpack scope. Never invoke its save function."""
    found = page.evaluate('''() => {
      const el = document.querySelector('#goods_create');
      if (!el) return false;
      let fiber = el[Object.keys(el).find(k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'))];
      for (let n = 0; fiber && n < 100; n++, fiber = fiber.return) {
        const instance = fiber.stateNode;
        if (instance?.formApi && instance.saveFn) { window.__pddHttpDraftForm = instance; return true; }
      }
      return false;
    }''')
    if not found:
        raise ValueError('当前编辑页结构未适配，未调用任何保存函数。')
    session = page.context.new_cdp_session(page)
    try:
        function = session.send('Runtime.evaluate', {
            'expression': 'window.__pddHttpDraftForm.saveFn', 'returnByValue': False})['result']
        properties = session.send('Runtime.getProperties', {'objectId': function['objectId'], 'ownProperties': False})
        scope = next(p['value'] for p in properties.get('internalProperties', []) if p['name'] == '[[Scopes]]')
        entries = session.send('Runtime.getProperties', {'objectId': scope['objectId'], 'ownProperties': True})
        for entry in entries.get('result', []):
            if not entry['name'].isdigit() or not entry.get('value', {}).get('objectId'):
                continue
            variables = session.send('Runtime.getProperties', {'objectId': entry['value']['objectId'], 'ownProperties': True})
            for variable in variables.get('result', []):
                value = variable.get('value', {})
                if variable['name'] != 'r' or value.get('type') != 'function':
                    continue
                result = session.send('Runtime.callFunctionOn', {
                    'objectId': value['objectId'], 'returnByValue': True,
                    'functionDeclaration': "function(){if(typeof this.e==='function'&&this.c&&this.m){window.__pddHttpRequire=this;return true}return false}"})
                if result.get('result', {}).get('value'):
                    return
        raise ValueError('未找到已适配的页面数据转换模块，未保存。')
    finally:
        session.detach()


def build_payload(context, page, product, dispatch=None):
    """Capture the native serializer's complete body, blocking EVERY native save.

    No fake success is returned to the merchant page. Preparation mode blocks
    the request; saving mode forwards it once after source/payload checks.
    """
    validate_source(product)
    merchant_images = product.get('_merchant_images')
    if dispatch is not None:
        if not isinstance(merchant_images, dict):
            raise ValueError('必须先上传商家图片，不能直接用来源图片地址保存草稿。')
        for url in product_image_urls(product):
            validate_merchant_image(merchant_images.get(url))
    acquire_native_runtime(page)
    captured = []
    problems = []

    def intercept(route):
        path = urlsplit(route.request.url).path
        if path in DRAFT_PATHS:
            try:
                body = route.request.post_data_json
                validate_payload(body)
                if body['goods_name'] != product['title'] or len(body['skus']) != len(product['skus']):
                    raise ValueError('请求标题或SKU数量与采集商品不符，已拦截。')
                for actual, source in zip(body['skus'], product['skus']):
                    if (actual['multi_price'], actual['price'], actual['quantity_delta']) != (
                            source['group_price_cents'], source['single_price_cents'], source['stock']):
                        raise ValueError('请求中的SKU价格或库存发生变化，已拦截。')
                    names = [s.get('spec_name') for s in actual['spec']]
                    if names != list(source['specs'].values()):
                        raise ValueError('请求中的SKU规格不一致，已拦截。')
                for image_type, key in [(1, 'main_images'), (2, 'detail_images')]:
                    if sum(g.get('type') == image_type for g in body['gallery']) != len(product[key]):
                        raise ValueError('请求中的图片数量不一致，已拦截。')
                ids = parse_qs(urlsplit(page.url).query)
                if (ids.get('id') != [str(body['goods_commit_id'])]
                        or ids.get('goods_id') != [str(body['goods_id'])]):
                    raise ValueError('请求编号与当前编辑页不符，已拦截。')
                captured.append(body)
            except Exception as error:
                problems.append(str(error))
            if dispatch is not None and captured and not problems:
                dispatch(route, body)
                return
            route.fulfill(status=200, content_type='application/json', body=json.dumps({
                'success': False, 'error_code': -314159, 'error_msg': 'LOCAL_PREPARATION_ONLY'}))
        elif '/edit/commit/submit' in path:
            problems.append('准备阶段出现上架请求，已阻止。')
            route.abort()
        else:
            route.continue_()

    pattern = '**/glide/**'
    page.route(pattern, intercept)
    try:
        script = Path(__file__).with_name('http_draft_prepare.js').read_text(encoding='utf-8')
        summary = page.evaluate(script, {'product': product})
        deadline = time.monotonic() + 60
        while not captured and not problems:
            if page.evaluate('Boolean(window.__pddHttpPreparation?.done)'):
                raise RuntimeError('页面未能生成完整请求体。原生保存请求已拦截，没有提交空草稿。')
            if time.monotonic() >= deadline:
                raise RuntimeError('组装请求超时。原生保存请求保持拦截，没有发送保存。')
            page.wait_for_timeout(100)
        if problems:
            raise RuntimeError(problems[0])
        page.wait_for_function('window.__pddHttpPreparation?.done === true', timeout=5000)
        return captured[0], summary
    finally:
        # Keep this page's draft-write guard in place until the one connection
        # ends. Never release a delayed native save after a preparation timeout.
        pass


def check_previous_attempt(journal, retry_rejected=False, retry_unknown=None):
    """Read only local history; an empty editor cannot settle a previous POST."""
    if not journal.exists():
        return None
    previous = json.loads(journal.read_text(encoding='utf-8'))
    if previous.get('stage') == 'server_acknowledged':
        return previous
    if retry_unknown is not None and str(retry_unknown) != journal.stem:
        raise ValueError('指定重试的草稿编号与当前编辑页不符，没有发送。')
    if (previous.get('stage') == 'preparation_failed'
            and previous.get('save_requests_sent') == 0):
        return None
    if (retry_unknown is not None
            and previous.get('stage') == 'outcome_unknown'):
        return None
    if (retry_rejected and previous.get('stage') in {'server_rejected', 'not_confirmed'}
            and previous.get('http_status') == 200 and previous.get('error_code') is not None):
        return None
    if previous.get('stage') in {'server_rejected', 'not_confirmed'}:
        reason = f"上次平台未确认保存成功，业务码 {previous.get('error_code')}"
        recovery = '修复被拒原因后，可使用 --retry-rejected 明确重做一次。'
    elif previous.get('stage') == 'preparation_failed' and not previous.get('save_requests_sent'):
        reason = '上次在准备请求时失败，记录显示没有发出保存请求'
    else:
        reason = '上次保存请求可能已经发出，但没有记录到确定结果'
        recovery = (f'如需明确重发这条草稿一次，启动参数使用 --retry-unknown {journal.stem}；'
                    '旧记录会保留。')
    if previous.get('stage') == 'preparation_failed':
        recovery = '未重发保存请求。'
    raise RuntimeError(
        f'草稿 {journal.stem}：{reason}。本次在准备前停止，没有发送保存请求。'
        f'空白编辑页不能判断后台是否已保存；未回读、未重发。记录：{journal}。{recovery}')


def save_native_once(context, page, product, store_name, journal_directory,
                     retry_rejected=False, retry_unknown=None):
    """Send the page's normal authenticated HTTP request, with no form clicking.

    The native transport keeps the normal page-generated request metadata. Its
    outgoing body is checked in the route BEFORE any save is allowed through.
    """
    validate_source(product)
    if store_name not in page.locator('body').inner_text(timeout=5000):
        raise ValueError('编辑页店铺不符，未保存。')
    query = parse_qs(urlsplit(page.url).query)
    commit_id = query.get('id', [''])[0]
    if not commit_id.isdigit() or not query.get('goods_id', [''])[0].isdigit():
        raise ValueError('没有当前编辑页编号，未保存。')
    if retry_unknown is not None and str(retry_unknown) != commit_id:
        raise ValueError('指定重试的草稿编号与当前编辑页不符，没有发送。')
    journal_directory.mkdir(parents=True, exist_ok=True)
    journal = journal_directory / f'{commit_id}.json'
    previous = check_previous_attempt(journal, retry_rejected, retry_unknown)
    if previous is not None:
        return {'status': 'already_saved', 'goods_commit_id': commit_id, 'readback_performed': False}
    archived = None
    if journal.exists():
        old = json.loads(journal.read_text(encoding='utf-8'))
        if old.get('source_goods_id') not in (None, str(product['goods_id'])):
            raise ValueError('旧请求的来源商品与本次不同，没有重发。')
        if old.get('store') not in (None, store_name):
            raise ValueError('旧请求的店铺与本次不同，没有重发。')
        archived = journal.with_name(f"{commit_id}.{old.get('stage', 'previous')}-{time.time_ns()}.json")
        journal.rename(archived)
    record = {'stage': 'preparing', 'source_goods_id': product['goods_id'], 'goods_commit_id': commit_id,
              'title': product['title'], 'sku_count': len(product['skus']), 'store': store_name,
              'save_requests_sent': 0, 'publish_requested': False, 'readback_performed': False}
    if archived is not None:
        record['previous_attempt_file'] = archived.name
        record['explicit_unknown_retry'] = retry_unknown is not None
    with journal.open('x', encoding='utf-8') as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)

    def update(**fields):
        record.update(fields)
        journal.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')

    replies = []

    def dispatch(route, body):
        if record['save_requests_sent']:
            route.abort()
            return
        update(stage='dispatching', save_requests_sent=1,
               payload_sha256=hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest())
        # Forward the exact native request with its existing URL, headers and
        # body. Do not reconstruct or log authentication/request metadata.
        response = None
        try:
            response = route.fetch(timeout=30000, max_redirects=0, max_retries=0)
            try:
                value = response.json()
            except Exception:
                value = None
            replies.append((response.status, value))
            response_fields = {'http_status': response.status,
                               'response_json_received': isinstance(value, dict)}
            if isinstance(value, dict):
                response_fields.update(
                    response_success=value.get('success'),
                    error_code=value.get('error_code', value.get('errorCode')),
                    error_message=value.get('error_msg', value.get('errorMsg', '')))
            update(**response_fields)
            # Persist the business result before delivering it back to the page.
            # A closed page or a native callback timeout cannot undo this reply.
            if response.status == 200 and isinstance(value, dict):
                if value.get('success') is True:
                    update(stage='server_acknowledged', http_status=200, response_success=True,
                           gallery_count=len(body['gallery']))
                elif value.get('success') is False:
                    update(stage='server_rejected', http_status=200, response_success=False,
                           error_code=value.get('error_code', value.get('errorCode')),
                           error_message=value.get('error_msg', value.get('errorMsg', '')))
            try:
                route.fulfill(response=response)
            except Exception:
                update(page_delivery_error=True)
                raise
        except Exception as error:
            with suppress(Exception):
                route.abort()
            if record['stage'] in {'server_acknowledged', 'server_rejected'}:
                return
            update(transport_error_type=type(error).__name__)
            raise RuntimeError('未取得保存响应，已停止；不会重新发送。') from None
        finally:
            if response is not None:
                with suppress(Exception):
                    response.dispose()

    def rejection_error():
        return RuntimeError(
            f"平台拒绝保存，业务码 {record.get('error_code')}：{record.get('error_message', '')}；未自动重试。")

    try:
        update(stage='uploading_images')
        acquire_native_runtime(page)
        config_path = ROOT / 'config.local.json'
        config = json.loads(config_path.read_text(encoding='utf-8-sig')) if config_path.is_file() else {}
        images = prepare_shop_images(
            page, product, store_name, ROOT / 'data' / 'products.sqlite3',
            journal_directory / 'images' / f'{commit_id}.json', set(config.get('image_hosts') or []),
            progress=lambda message: print(message, flush=True))
        upload_product = dict(product, _merchant_images=images)
        update(stage='preparing', merchant_image_count=len(images))
        payload, summary = build_payload(context, page, upload_product, dispatch=dispatch)
        if not replies:
            raise RuntimeError('没有收到保存响应。')
        status, result = replies[0]
        if status != 200 or not isinstance(result, dict):
            raise RuntimeError('没有取得有效保存响应。')
        if record['stage'] == 'server_rejected':
            raise rejection_error()
        if result.get('success') is not True:
            raise RuntimeError('保存响应缺少明确的业务结果，没有当作成功。')
        update(pending_attributes=summary.get('pending_attributes', []))
        return dict(record)
    except Exception:
        if record['stage'] == 'server_acknowledged':
            update(page_completion_error=True)
            return dict(record)
        if record['stage'] == 'server_rejected':
            raise rejection_error() from None
        update(stage='outcome_unknown' if record['save_requests_sent'] else 'preparation_failed')
        raise


def validate_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError('请求体必须是完整的 JSON 对象。')
    required = ['goods_commit_id', 'goods_id', 'cat_id', 'goods_type', 'goods_name', 'skus', 'gallery']
    if any(payload.get(key) in (None, '', []) for key in required):
        raise ValueError('请求体缺少草稿ID、店铺商品ID、类目、类型、标题、SKU或图片；不能发送采集原始JSON。')
    for key in ['goods_commit_id', 'goods_id', 'cat_id']:
        if not str(payload[key]).isdigit() or int(payload[key]) <= 0:
            raise ValueError(f'{key} 必须是当前店铺编辑页的真实编号。')
    if payload.get('is_shop') not in (None, 0, '0', False):
        raise ValueError('这段演示只保存新商品草稿，不处理在售商品。')
    if not isinstance(payload['goods_name'], str) or not payload['goods_name'].strip():
        raise ValueError('不允许保存空标题。')
    if not isinstance(payload['skus'], list) or any(not isinstance(s, dict) for s in payload['skus']):
        raise ValueError('skus 必须是完整的规格列表。')
    for sku in payload['skus']:
        for key in ['multi_price', 'price', 'quantity_delta', 'spec']:
            if key not in sku:
                raise ValueError(f'SKU 缺少网页保存字段 {key}。')
        for key in ['multi_price', 'price']:
            if type(sku[key]) is not int or sku[key] <= 0:
                raise ValueError('SKU价格必须是正整数分，不接受猜测金额单位。')
        if type(sku['quantity_delta']) is not int:
            raise ValueError('SKU库存变化量必须是整数。')
    gallery = payload['gallery']
    if not isinstance(gallery, list) or any(not isinstance(g, dict) for g in gallery):
        raise ValueError('gallery 必须是网页保存使用的图片列表。')
    if not any(g.get('type') == 1 and g.get('url') for g in gallery):
        raise ValueError('缺少真实主图。')
    if not any(g.get('type') == 2 and g.get('url') for g in gallery):
        raise ValueError('缺少真实详情图。')


def save_once(context, page, payload, store_name, journal_directory):
    """Exactly one POST; the response itself is checked, with no later GET/query."""
    validate_payload(payload)
    parts = urlsplit(page.url)
    if (parts.scheme, parts.hostname, parts.path) != ('https', 'mms.pinduoduo.com', '/goods/goods_add/index'):
        raise ValueError('请先在当前Chrome打开目标店铺的新商品编辑页。')
    query = parse_qs(parts.query)
    if query.get('id') != [str(payload['goods_commit_id'])] or query.get('goods_id') != [str(payload['goods_id'])]:
        raise ValueError('请求体编号与当前编辑页不一致，未发送。不能使用来源商品ID代替店铺新商品ID。')
    if store_name not in page.locator('body').inner_text(timeout=5000):
        raise ValueError('当前页面没有确认到目标店铺名称，未发送。')

    path = ('/glide/v2/mms/edit/commit/update' if payload.get('sku_type') == 1
            else '/glide/mms/goodsCommit/action/edit')
    assert path in DRAFT_PATHS
    journal_directory.mkdir(parents=True, exist_ok=True)
    journal = journal_directory / f"{payload['goods_commit_id']}.json"
    record = {
        'stage': 'dispatch_reserved', 'store': store_name,
        'goods_commit_id': str(payload['goods_commit_id']),
        'title': payload['goods_name'], 'sku_count': len(payload['skus']),
        'payload_sha256': hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        'publish_requested': False,
    }
    # Reserve before the request. A timeout may still mean the server saved it.
    # Never delete this guard automatically or retry an uncertain save.
    with journal.open('x', encoding='utf-8') as stream:
        json.dump(record, stream, ensure_ascii=False, indent=2)

    def record_status(stage, **fields):
        record.update(stage=stage, **fields)
        journal.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')

    try:
        response = context.request.post(
            ORIGIN + path, data=payload,
            headers={'Origin': ORIGIN, 'Referer': page.url, 'Content-Type': 'application/json'},
            timeout=30000, max_redirects=0, max_retries=0,
        )
    except Exception:
        record_status('outcome_unknown')
        raise RuntimeError(f'保存响应未确认，没有重试。请人工查看草稿箱。请求记录：{journal}') from None
    http_status = response.status
    try:
        result = response.json()
    except Exception:
        record_status('outcome_unknown', http_status=http_status)
        raise RuntimeError('响应不是JSON，没有当作成功，也没有重试。') from None
    finally:
        response.dispose()
    if not isinstance(result, dict):
        record_status('outcome_unknown')
        raise RuntimeError('响应结构未适配，未推断保存成功。')
    if http_status != 200 or result.get('success') is not True:
        error_code = result.get('error_code', result.get('errorCode'))
        record_status('not_confirmed', http_status=http_status, error_code=error_code)
        raise RuntimeError(f'平台未确认保存成功：HTTP {http_status}，业务码 {error_code}。没有重试。')
    record_status('server_acknowledged', http_status=http_status)
    return {'status': 'server_acknowledged', 'goods_commit_id': payload['goods_commit_id'],
            'sku_count': len(payload['skus']), 'readback_performed': False, 'publish_requested': False}


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='真实店铺草稿单次HTTP保存；不发布、不回读')
    parser.add_argument('--payload', type=Path, help='可选：已有的完整保存请求体；默认自动生成')
    parser.add_argument('--store', help='默认读取本项目店铺配置')
    parser.add_argument('--goods-id', default='998202043947', help='默认本次测试商品998202043947')
    parser.add_argument('--prepare-only', action='store_true', help='只生成并检查请求体，不提交')
    parser.add_argument('--retry-rejected', action='store_true', help='明确拒绝的旧请求修复后重做一次；超时结果不明仍禁止')
    parser.add_argument('--retry-unknown', metavar='草稿编号',
                        help='明确将该编号的结果未知请求重新提交一次，保留旧记录；可能重复保存')
    parser.add_argument('--cdp-url', default='chrome')
    parser.add_argument('--journal-dir', type=Path, default=ROOT / 'data' / 'http-draft-save-attempts')
    args = parser.parse_args()
    if args.retry_unknown is not None and not args.retry_unknown.isdigit():
        parser.error('--retry-unknown 必须填写要重发的草稿编号。')
    if args.retry_unknown is not None and (args.payload is not None or args.prepare_only):
        parser.error('--retry-unknown 用于自动组装并重新保存，不与 --payload 或 --prepare-only 同用。')
    config = json.loads((ROOT / 'config.local.json').read_text(encoding='utf-8-sig')) if (ROOT / 'config.local.json').is_file() else {}
    store_name = args.store or config.get('merchant', {}).get('expected_store_name')
    if not store_name:
        raise ValueError('未配置目标店铺名称，请设置--store。')
    payload = json.loads(args.payload.read_text(encoding='utf-8-sig')) if args.payload else None
    if payload is not None:
        validate_payload(payload)
    print('只连接一次当前Chrome；准备完整商品保存请求，不回读，不上架。', flush=True)
    print('HTTP保存直接发送商品数据，不填写可见表单；编辑页保持空白不代表保存结果。', flush=True)
    with connected_browser(args.cdp_url) as browser:
        candidates = [(ctx, p) for ctx in browser.contexts for p in ctx.pages
                      if urlsplit(p.url).hostname == 'mms.pinduoduo.com'
                      and urlsplit(p.url).path == '/goods/goods_add/index'
                      and (payload is None or parse_qs(urlsplit(p.url).query).get('id') == [str(payload['goods_commit_id'])])]
        if len(candidates) != 1:
            raise RuntimeError('没有唯一匹配的店铺商品编辑页，未保存。')
        context, page = candidates[0]
        if store_name not in page.locator('body').inner_text(timeout=5000):
            raise ValueError('当前编辑页不是目标店铺，未保存。')
        if not args.prepare_only and payload is None:
            commit_id = parse_qs(urlsplit(page.url).query).get('id', [''])[0]
            if not commit_id.isdigit():
                raise ValueError('没有当前编辑页编号，未保存。')
            if args.retry_unknown is not None and args.retry_unknown != commit_id:
                raise ValueError('指定重试的草稿编号与当前编辑页不符，没有发送。')
            previous = check_previous_attempt(args.journal_dir / f'{commit_id}.json',
                                              args.retry_rejected, args.retry_unknown)
            if previous is not None:
                print(f'草稿 {commit_id} 上次已收到平台保存成功响应；本次未重复发送，未回读。', flush=True)
                return
        if payload is None:
            source_pages = [p for p in context.pages if urlsplit(p.url).hostname == 'mobile.yangkeduo.com'
                            and parse_qs(urlsplit(p.url).query).get('goods_id') == [args.goods_id]]
            if len(source_pages) != 1:
                raise ValueError('请在同一个Chrome保留唯一的来源商品页，未读取其他商品。')
            product = normalize_product_state(source_pages[0].evaluate(READ_PRODUCT_STATE), args.goods_id)
            print(f"已读取 {product['title']}，{len(product.get('skus') or [])}条SKU。", flush=True)
            if not args.prepare_only:
                if args.retry_unknown is not None:
                    print(f'明确重发草稿 {commit_id} 一次；旧记录保留，不自动循环重试。', flush=True)
                result = save_native_once(context, page, product, store_name, args.journal_dir,
                                          args.retry_rejected, args.retry_unknown)
                print('平台已返回保存成功响应；未回读、未上架。', flush=True)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return
            payload, summary = build_payload(context, page, product)
            print(f"完整请求已生成：{len(payload['skus'])}条SKU，{len(payload['gallery'])}条图片。", flush=True)
            if summary.get('pending_attributes'):
                print('平台属性中未匹配项：' + '、'.join(summary['pending_attributes']), flush=True)
        if args.prepare_only:
            print('仅准备完成；没有发送真实草稿保存请求。', flush=True)
            return
        result = save_once(context, page, payload, store_name, args.journal_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(f'已停止：{error}', file=sys.stderr)
        raise SystemExit(1)
