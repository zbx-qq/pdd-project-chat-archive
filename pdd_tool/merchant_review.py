"""Provisional form values explicitly authorized for the user's draft review.

No product-brand claim is inferred from the compatible phone's brand. These
values are recorded as suggestions, never as verified business requirements.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from playwright.sync_api import Error as PlaywrightError

from .core import ToolError
from .merchant_attributes import fill_attribute


def review_plan(prepared):
    product = prepared['product']
    title = product.get('title', '')
    models = prepared.get('dimensions', {}).get('型号', [])
    attributes = {}
    origins = {}
    aliases = {'适用手机品牌': '适用品牌', '适用机型': '适用型号', '材质': '保护套质地'}
    supported = {'品牌', '适用品牌', '适用型号', '保护套质地', '款式', '流行元素', '风格', '包装方式'}
    for attribute in product.get('attributes') or []:
        if attribute.get('conflicting'):
            continue
        name = aliases.get(attribute.get('name'), attribute.get('name'))
        values = attribute.get('values') or ([attribute['value']] if attribute.get('value') else [])
        if name in supported and values:
            attributes[name] = values[0] if len(values) == 1 else list(values)
            origins[name] = 'source_product_attribute'
    if models and all(re.match(r'^iphone\b', model, re.I) for model in models):
        attributes.setdefault('适用品牌', 'Apple/苹果')
        origins.setdefault('适用品牌', 'sku_models_draft_suggestion')
    if models and '适用型号' not in attributes:
        attributes['适用型号'] = list(models)
        origins['适用型号'] = 'source_sku_models'
    for name, word, value in [('保护套质地', '硅胶', '硅胶'), ('款式', '全包', '全包式')]:
        if word in title:
            attributes.setdefault(name, value)
            origins.setdefault(name, 'title_draft_suggestion')
    # Compatible brand must precede the dependent model selector.
    attributes = {name: attributes[name] for name in ['品牌', '适用品牌', '适用型号', '保护套质地', '款式', '流行元素', '风格', '包装方式'] if name in attributes}
    skus = product.get('skus', [])
    prices = [sku['single_price_cents'] for sku in skus
              if type(sku.get('single_price_cents')) is int and sku['single_price_cents'] > 0]
    return {'attributes': attributes, 'attribute_origins': origins,
            'reference_price_cents': max(prices) + 100 if prices and len(prices) == len(skus) else None,
            'reference_price_rule': '最高单买价加1元，暂用于草稿，待老板确认',
            'dispatch_label': '48小时发货及揽收', 'shipping_rule': '沿用当前页面选中的模板',
            'product_brand': attributes.get('品牌'), 'requires_owner_review': True}


def fill_product_attributes(page, prepared, find_item):
    plan = review_plan(prepared)
    result = {'status': 'provisional', 'plan': plan, 'filled': {}, 'attribute_results': {},
              'pending': [],
              'requires_owner_review': True}
    for name, value in plan['attributes'].items():
        values = value if isinstance(value, list) else [value]
        failures = []
        for attempt in range(1, 4):
            try:
                # Resolve again after dependent controls or menus rebuild.
                # fill_attribute reads existing tags and skips selected values.
                item = find_item(page, name)
                selected = fill_attribute(page, item, name, values)
                result['attribute_results'][name] = {**selected, 'attempt_count': attempt,
                                                     'attempt_errors': list(failures)}
                if selected['status'] == 'selected':
                    result['filled'][name] = value
                    print(f'商品属性：{name} = {len(values)}个型号' if name == '适用型号' else f'商品属性：{name} = {value}', flush=True)
                    break
                reason = f'未选中：{selected["missing"]}；额外项：{selected["extra"]}'
                failures.append({'attempt': attempt, 'code': 'ATTRIBUTE_PARTIAL', 'message': reason})
                pending = f'{name}尚未完全匹配（已尝试{attempt}次）；{reason}'
            except (ToolError, PlaywrightError) as error:
                failures.append({'attempt': attempt, 'code': getattr(error, 'code', type(error).__name__),
                                 'message': str(error)})
                result['attribute_results'][name] = {'status': 'failed', 'expected': values,
                                                     'attempt_count': attempt, 'attempt_errors': list(failures)}
                pending = f'{name}拟填“{value}”，尚未确认选择成功（已尝试{attempt}次）：{error}'
            if attempt == 3:
                result['attribute_results'][name]['attempt_errors'] = list(failures)
                result['pending'].append(pending)
                break
            print(f'商品属性：{name}未完成，1秒后第{attempt}次重试，只补本字段未选中的值。', flush=True)
            page.wait_for_timeout(1000)
    if not plan['product_brand']:
        result['pending'].append('商品自身品牌尚不确定，未把适用手机品牌当作商品品牌填写')
    result['pending'].append('草稿拟值待老板确认；原属性与根据标题/SKU拟定的值已分别记录来源')
    return result


def fill_review_settings(page, prepared, find_item, select_option=None):
    result = fill_product_attributes(page, prepared, find_item)
    plan = result['plan']

    reference = plan['reference_price_cents']
    if reference is not None:
        try:
            item = find_item(page, '商品参考价')
            field = item.locator('input[type="text"],input[type="number"]')
            if field.count() != 1:
                raise ToolError('FILL_REVIEW_REFERENCE', '商品参考价输入框不唯一')
            value = format(Decimal(reference) / 100, '.2f')
            field.fill(value)
            field.press('Tab')
            if Decimal(field.input_value()) != Decimal(reference) / 100:
                raise ToolError('FILL_REVIEW_READBACK', '商品参考价回读不一致')
            result['filled']['商品参考价'] = value
            print(f'草稿拟值：商品参考价 = {value}元（最高单买价加1元，待老板确认）。', flush=True)
        except (ToolError, PlaywrightError, InvalidOperation) as error:
            result['pending'].append(f'商品参考价未确认填写成功：{error}')
    else:
        result['pending'].append('没有完整单买价依据，未拟定商品参考价')

    try:
        item = find_item(page, '承诺发货时间')
        label = item.locator('label[data-testid="beast-core-radio"]').filter(
            has_text=re.compile(r'^\s*48小时发货及揽收\s*$'))
        if label.count() != 1 or label.locator('input[type="radio"]').count() != 1:
            raise ToolError('FILL_REVIEW_DISPATCH', '未找到唯一的48小时发货选项')
        radio = label.locator('input[type="radio"]')
        if not radio.is_checked():
            label.click()
        if not radio.is_checked():
            raise ToolError('FILL_REVIEW_READBACK', '48小时发货选项未选中')
        result['filled']['承诺发货时间'] = plan['dispatch_label']
        print('草稿拟值：48小时发货及揽收（待老板确认）。', flush=True)
    except (ToolError, PlaywrightError) as error:
        result['pending'].append(f'发货时限未确认：{error}')

    # Read even a collapsed service section; do not switch to an unverified
    # shipping template or make a free-shipping promise.
    try:
        shipping = page.locator('#goods_create [id="service.is_default_template_id"]')
        checked = shipping.locator('input[type="radio"]:checked')
        if shipping.count() != 1 or checked.count() != 1:
            raise ToolError('FILL_REVIEW_SHIPPING', '无法确认当前选中的运费模板')
        label = checked.locator('xpath=ancestor::label[1]').inner_text().strip()
        if not label or label in {'其他模板', '同城配送'}:
            raise ToolError('FILL_REVIEW_SHIPPING', f'当前选项“{label}”还需要具体模板信息')
        result['filled']['运费模板（沿用）'] = label
        print(f'草稿拟值：运费沿用“{label}”（待老板确认）。', flush=True)
    except (ToolError, PlaywrightError) as error:
        result['pending'].append(f'运费设置保持原样，尚未核对具体模板：{error}')

    return result
