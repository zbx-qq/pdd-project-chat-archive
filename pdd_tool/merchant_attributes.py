"""Select actual merchant attribute options and verify the selected labels."""
from __future__ import annotations

import re
import time
import unicodedata
from contextlib import suppress

from playwright.sync_api import Error as PlaywrightError

from .core import ToolError
from .ui_guard import ui_operation


OPTIONS = ('[role="option"],[data-testid="beast-core-select-option"],'
           '[data-testid="beast-core-select-option-label"],[class*="ST_option_"],[class*="ST_optionItem_"]')
PANELS = ('[role="listbox"],[data-testid="beast-core-select-popup"],'
          '[data-testid="beast-core-select-options"],[class*="ST_dropdown"],'
          '[class*="ST_dropDown"],[class*="ST_optionsWrapper"]')


def value_key(value, name):
    text = unicodedata.normalize('NFKC', value).strip().casefold()
    text = re.sub(r'\s+', '', text)
    if name == '适用品牌' and text in {'apple', '苹果', 'apple/苹果', '苹果/apple', 'apple苹果'}:
        return 'apple/苹果'
    if name == '适用型号' and text.startswith('苹果iphone'):
        text = text[2:]
    elif name == '适用型号' and re.fullmatch(r'苹果(?:[1-9]\d?|x|xr|xs|se)(?:plus|pro|max|promax|air)?', text):
        # Accept an unambiguous SKU spelling when no source attribute exists.
        # A combined option such as 苹果7PLUS/苹果8PLUS remains unmatched.
        text = 'iphone' + text[2:]
    return text


def selected_values(item, multiple):
    tags = item.locator('[data-testid="beast-core-tagGroup-tag"]')
    if multiple or tags.count():
        return list(dict.fromkeys(t.strip() for t in tags.all_inner_texts() if t.strip()))
    values = item.locator('input[data-testid="beast-core-select-htmlInput"]').evaluate_all(
        'els=>els.map(el=>el.value).filter(Boolean)')
    if values:
        return values
    text = item.locator('[class*="ST_selectValueSingle_"]').all_inner_texts()
    return [t.strip() for t in text if t.strip() and t.strip() not in {'请选择', '请输入品牌名称搜索'}]


def click_attribute_element(page, target, name, *, option_value=None):
    """Click one verified attribute element without animation-frame waits."""
    if target.count() != 1:
        raise ToolError('ATTRIBUTE_CLICK_AMBIGUOUS', f'属性“{name}”的点击目标不唯一或不存在。')
    handle = target.element_handle(timeout=4000)
    if handle is None:
        raise ToolError('ATTRIBUTE_CLICK_UNAVAILABLE', f'属性“{name}”的点击目标已消失。')
    try:
        text = handle.inner_text().strip()
        if option_value is not None and value_key(text, name) != value_key(option_value, name):
            raise ToolError('ATTRIBUTE_OPTION_CHANGED', f'属性“{name}”的候选“{option_value}”已经变化，未点击。')
        clicked = handle.evaluate('''(el,expectedText)=>{
          if(!el.isConnected || (el.innerText||'').trim()!==expectedText)return false;
          const style=getComputedStyle(el);
          if(!el.getClientRects().length || style.visibility!=='visible' ||
             el.closest(':disabled,[disabled],[aria-disabled="true"],[data-disabled="true"]'))return false;
          el.scrollIntoView({behavior:'instant',block:'center',inline:'nearest'});
          el.click();return true;
        }''', text)
        if not clicked:
            raise ToolError('ATTRIBUTE_CLICK_UNAVAILABLE', f'属性“{name}”的目标不可见、已禁用或已变化，未点击。')
        page.wait_for_timeout(1000)
    finally:
        handle.dispose()


def open_options(page, item, field, name):
    header = item.locator('[data-testid="beast-core-select-header"]:visible')
    if header.count() > 1:
        raise ToolError('ATTRIBUTE_CLICK_AMBIGUOUS', f'属性“{name}”存在多个下拉入口，未点击。')
    target = header if header.count() == 1 else field
    click_attribute_element(page, target, name)


def close_options(field, multiple):
    # Escape focuses the input before delivering the key. In a searchable
    # single-select that can enter search mode again and hide/reset the label.
    # Commit the actual option click by leaving the input instead.
    if multiple:
        field.press('Escape', timeout=1000)
    else:
        field.blur(timeout=1000)


def control_evidence(item):
    """Small, field-local diagnostics; never serialize the merchant page."""
    return item.evaluate('''root=>({
      inputs:Array.from(root.querySelectorAll('input')).map(el=>({value:el.value,
        readonly:el.readOnly,focused:el===document.activeElement})),
      mirrors:Array.from(root.querySelectorAll('[class*="IPT_mirror_"], [class*="ST_selectValueSingle_"]'))
        .map(el=>(el.innerText||'').trim().slice(0,200)),
      tags:Array.from(root.querySelectorAll('[data-testid="beast-core-tagGroup-tag"]'))
        .map(el=>(el.innerText||'').trim().slice(0,200))
    })''')


def matching_option(page, desired, name):
    candidates = page.locator(OPTIONS)
    # Each branch needs its own visibility check; hidden portals may coexist.
    wanted = value_key(desired, name)
    # Batch option inspection: a model list can have hundreds of options.
    details = candidates.evaluate_all('''els=>els.slice(0,1000).map((el,index)=>({index,
      text:el.innerText||'',visible:!!el.getClientRects().length&&getComputedStyle(el).visibility==='visible'}))''')
    indices = [d['index'] for d in details if d['visible'] and value_key(d['text'], name) == wanted]
    if len(indices) > 1:
        indices = candidates.evaluate_all('(els,ids)=>ids.filter(i=>!ids.some(j=>j!==i&&els[j].contains(els[i])))', indices)
    matches = [candidates.nth(i) for i in indices]
    if not matches:
        # Text matching is restricted to a recognized open dropdown. Never use
        # a page-wide word such as "硅胶" from a recommendation card.
        panels = page.locator(PANELS)
        visible = [panels.nth(i) for i in range(panels.count()) if panels.nth(i).is_visible()]
        if len(visible) == 1:
            options = visible[0].get_by_text(desired, exact=True)
            matches = [options.nth(i) for i in range(options.count()) if options.nth(i).is_visible()]
    if len(matches) > 1:
        raise ToolError('ATTRIBUTE_OPTION_AMBIGUOUS', f'属性“{name}”中“{desired}”有多个候选，未猜测选择。')
    if not matches:
        return None
    option = matches[0]
    if option.locator('xpath=ancestor-or-self::button').count():
        raise ToolError('ATTRIBUTE_OPTION_UNVERIFIED', '属性候选位于按钮中，未当作普通下拉选项。')
    if option.get_attribute('aria-disabled') == 'true' or option.get_attribute('data-disabled') == 'true':
        return None
    return option


@ui_operation
def fill_attribute(page, item, name, values):
    fields = item.locator('input[data-testid="beast-core-select-htmlInput"]')
    if fields.count() != 1:
        raise ToolError('ATTRIBUTE_CONTROL_MISSING', f'属性“{name}”没有唯一选择框。')
    field = fields
    if not field.is_enabled():
        raise ToolError('ATTRIBUTE_CONTROL_DISABLED', f'属性“{name}”的选择框已禁用，未点击。')
    multiple = bool(item.locator('[class*="ST_selectValueMultiple_"]').count()
                    or item.locator('[aria-multiselectable="true"]').count()
                    or name == '适用型号')
    if len(values) > 1 and not multiple:
        raise ToolError('ATTRIBUTE_MULTIPLE_UNSUPPORTED', f'属性“{name}”有多个原值，页面尚未确认支持多选。')
    missing = []
    unmatched_options = {}
    uncommitted_query = False
    try:
        if not multiple:
            field.blur(timeout=1000)
        started = time.monotonic()
        # Opening and selecting each value now waits one second per click.
        # A fixed 60s cap would interrupt a normal 31-model selector.
        budget = max(60, len(values) * 3 + 10)
        for index, value in enumerate(values):
            if time.monotonic() - started > budget:
                missing.extend(values[index:])
                break
            chosen = {value_key(v, name) for v in selected_values(item, multiple)}
            if value_key(value, name) in chosen:
                continue
            open_options(page, item, field, name)
            option = None
            typed_search = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                option = matching_option(page, value, name)
                if option is not None:
                    break
                page.wait_for_timeout(100)
            if option is None and field.get_attribute('readonly') is None:
                # The observed multi-select exposes a real search input. Use
                # that input only; do not type into unrelated page controls.
                field.fill(value, timeout=3000)
                typed_search = True
                uncommitted_query = True
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    option = matching_option(page, value, name)
                    if option is not None:
                        break
                    page.wait_for_timeout(100)
            if option is None:
                missing.append(value)
                unmatched_options[value] = page.locator(OPTIONS).evaluate_all('''els=>els.filter(el=>el.getClientRects().length)
                  .slice(0,100).map(el=>(el.innerText||'').trim().slice(0,500))''')
                if typed_search:
                    # Leave no unselected query looking like a chosen value.
                    field.fill('', timeout=1000)
                    uncommitted_query = False
                close_options(field, multiple)
                continue
            # Re-check tags immediately before clicking: clicking a selected
            # option again would deselect it in a multi-select.
            if typed_search or value_key(value, name) not in {value_key(v, name) for v in selected_values(item, multiple)}:
                click_attribute_element(page, option, name, option_value=value)
                if not multiple:
                    # A search query is not a selection. A single-select must
                    # accept the click and close its option before readback.
                    option.wait_for(state='hidden', timeout=2500)
            close_options(field, multiple)
            deadline = time.monotonic() + 3
            ready_since = None
            while time.monotonic() < deadline:
                if value_key(value, name) in {value_key(v, name) for v in selected_values(item, multiple)}:
                    ready_since = ready_since or time.monotonic()
                    if time.monotonic() - ready_since >= 0.3:
                        uncommitted_query = False
                        break
                else:
                    ready_since = None
                page.wait_for_timeout(100)
            else:
                missing.append(value)
            if name == '适用型号' and (index == 0 or (index+1) % 5 == 0 or index+1 == len(values)):
                print(f'属性适用型号：已核对{index+1}/{len(values)}项。', flush=True)
        actual = selected_values(item, multiple)
        actual_keys = {value_key(v, name) for v in actual}
        missing = list(dict.fromkeys(missing + [v for v in values if value_key(v, name) not in actual_keys]))
        extra = [v for v in actual if value_key(v, name) not in {value_key(w, name) for w in values}]
        return {'status': 'selected' if not missing and not extra else 'partial',
                'selected': actual, 'expected': values, 'missing': missing, 'extra': extra,
                'unmatched_visible_options': unmatched_options,
                'control_evidence': control_evidence(item) if missing or extra else None}
    finally:
        # Preserve selected multi-select tags, and never let an uncommitted
        # search query look like a selected single value on the next attempt.
        with suppress(PlaywrightError):
            if (multiple or uncommitted_query) and field.get_attribute('readonly') is None:
                field.fill('', timeout=1000)
            close_options(field, multiple)
