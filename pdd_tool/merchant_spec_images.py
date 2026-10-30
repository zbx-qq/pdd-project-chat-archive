"""User-run SKU image uploads, with per-option preview verification."""
from __future__ import annotations

import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .core import ToolError, write_json
from .diagnostics import diagnostic_folder
from .ui_guard import ui_transaction


IMAGE_STATE = r'''async root=>{
  const images=Array.from(root.querySelectorAll('img')).map(el=>({
    src:el.currentSrc||el.src||'', complete:el.complete,
    width:el.naturalWidth,height:el.naturalHeight,
    visible:!!el.getClientRects().length&&getComputedStyle(el).visibility==='visible'
  }));
  const backgrounds=Array.from(root.querySelectorAll('[style*="background"], [class*="imageBox"]'));
  for(const el of backgrounds){
    const css=getComputedStyle(el).backgroundImage;
    const match=css.match(/^url\(["']?(.*?)["']?\)$/);
    if(!match||!el.getClientRects().length||getComputedStyle(el).visibility!=='visible')continue;
    const src=match[1];if(images.some(image=>image.src===src))continue;
    // CSS may still point at a broken remote image. Decode the displayed URL
    // through the browser cache; a CSS declaration alone never proves success.
    const image=new Image();image.src=src;
    await Promise.race([image.decode().catch(()=>{}),new Promise(resolve=>setTimeout(resolve,200))]);
    images.push({src,complete:image.complete,width:image.naturalWidth,height:image.naturalHeight,
      visible:true,background:true});
  }
  return {images,
  text:(root.innerText||'').slice(0,400),
  file_input_count:root.querySelectorAll('input[type="file"]').length
}}'''


def loaded_images(state):
    return [image for image in state['images'] if image['visible'] and image['complete']
            and image['width'] >= 32 and image['height'] >= 32 and image['src']
            and not image['src'].startswith('data:image/svg')
            and '.svg' not in image['src'].split('?')[0].lower()]


def image_mapping(prepared):
    first = next(iter(prepared['dimensions']))
    mapping = {}
    for sku in prepared['product']['skus']:
        mapping.setdefault(sku['specs'][first], set()).add(sku['image_url'])
    if any(len(urls) != 1 for urls in mapping.values()):
        raise ToolError('FILL_SPEC_IMAGE_MAPPING', '同一首规格有多张SKU图片，需要逐SKU图片控件适配。')
    return {value: next(iter(urls)) for value, urls in mapping.items()}


def image_container(page, value, *, require_file_input=False):
    field = page.locator('input[placeholder="规格类型1"]')
    block = page.locator('.goods-spec-row').filter(has=field)
    if block.count() != 1:
        raise ToolError('FILL_SPEC_IMAGE_AMBIGUOUS', '没有唯一的首规格行。')
    options = block.locator('input[placeholder="请输入规格名称"]')
    observed = options.evaluate_all('els=>els.map(el=>el.value)')
    if observed.count(value) != 1:
        raise ToolError('FILL_SPEC_IMAGE_AMBIGUOUS', f'规格“{value}”没有唯一的图片对应项。')
    option = options.nth(observed.index(value))
    # React can replace the file input with its loaded preview after uploading.
    # Keep the exact named option boundary when inspecting that preview.
    container = option.locator('xpath=ancestor::div[count(.//input[@placeholder="请输入规格名称"])=1 and (.//input[@type="file"] or .//img or .//*[contains(@style,"background-image") or contains(@class,"imageBox")])][1]')
    if container.count() != 1:
        raise ToolError('FILL_SPEC_IMAGE_CONTROL', f'规格“{value}”没有唯一图片区域，未猜测上传入口。')
    if require_file_input and container.locator('input[type="file"]').count() != 1:
        raise ToolError('FILL_SPEC_IMAGE_CONTROL', f'规格“{value}”没有唯一文件输入框，未猜测上传入口。')
    return container


def verify_spec_images(page, prepared, *, baseline=None, timeout_seconds=3, progress=None):
    """Inspect each named option, never a table-wide thumbnail count.

    After a new upload, reject the images already present before file selection.
    This proves a loaded UI preview, not the remote file's content hash.
    """
    mapping = image_mapping(prepared)
    started = time.monotonic()
    deadline = started + timeout_seconds
    next_log = started
    report = {'status': 'pending', 'expected_count': len(mapping), 'preview_count': 0,
              'preview_verified': False, 'remote_image_content_verified': False, 'items': []}
    while True:
        items = []
        for value in mapping:
            try:
                state = image_container(page, value).evaluate(IMAGE_STATE)
                images = loaded_images(state)
                if baseline is not None:
                    images = [image for image in images if image['src'] not in baseline.get(value, set())]
                failed = any(text in state['text'] for text in ('上传失败', '图片格式不支持', '图片上传出错'))
                items.append({'value': value, 'preview_count': len(images),
                              'loaded_preview': len(images) == 1 and not failed,
                              'upload_failed': failed, 'image_element_count': len(state['images'])})
            except ToolError as error:
                items.append({'value': value, 'loaded_preview': False, 'reason': str(error)})
        count = sum(item['loaded_preview'] for item in items)
        report.update(items=items, preview_count=count, elapsed_seconds=round(time.monotonic()-started, 1))
        if progress:
            progress(dict(report))
        ready = count == len(mapping)
        # Each option already proved a decoded, visible, non-placeholder image.
        # A complete successful pass wins even if that pass used the remaining
        # time budget. Do not report 14/14 as a failure waiting for another pass.
        if ready:
            report.update(status='previews_ready', preview_verified=True)
            print(f'规格图片：{count}/{len(mapping)}个规格均显示已加载的图片预览。', flush=True)
            return report
        if any(item.get('upload_failed') for item in items) or time.monotonic() >= deadline:
            report['reason'] = f'规格图片预览核验未通过：{count}/{len(mapping)}，未将选择文件当作上传完成。'
            return report
        if time.monotonic() >= next_log:
            print(f'规格图片核验：{count}/{len(mapping)}，已等{int(time.monotonic()-started)}秒。', flush=True)
            next_log = time.monotonic() + 5
        page.wait_for_timeout(150)


def enable_spec_images(page, expected_count, action_timeout_ms):
    """Retry only the checkbox entry; never toggle an already checked input."""
    report = {'status': 'pending', 'attempt_count': 0, 'attempts': []}
    actions = {'locate_toggle': '定位按钮', 'scroll_toggle': '滚动到按钮', 'click_toggle': '点击按钮',
               'verify_toggle': '核对勾选状态', 'wait_image_inputs': '等待图片输入框'}
    for attempt in range(1, 4):
        stage = 'locate_toggle'
        started = time.monotonic()
        try:
            field = page.locator('input[placeholder="规格类型1"]')
            block = page.locator('.goods-spec-row').filter(has=field)
            checkbox = block.locator('.goods-spec-check input[type="checkbox"]')
            if block.count() != 1 or checkbox.count() != 1:
                raise ToolError('FILL_SPEC_IMAGE_CONTROL', '未找到唯一的首规格“添加图片”控件。')
            clicked = False
            if not checkbox.is_checked():
                label = block.locator('.goods-spec-check label').filter(has_text='添加图片')
                if label.count() != 1:
                    raise ToolError('FILL_SPEC_IMAGE_CONTROL', '添加规格图片按钮不唯一或不存在。')
                with ui_transaction(page):
                    stage = 'scroll_toggle'
                    label.evaluate("el=>el.scrollIntoView({behavior:'instant',block:'center',inline:'nearest'})",
                                   timeout=action_timeout_ms)
                    stage = 'click_toggle'
                    state = label.evaluate('''el=>{
                      const row=el.closest('.goods-spec-row');
                      const boxes=row?.querySelectorAll('.goods-spec-check input[type="checkbox"]');
                      if(!el.isConnected || !row?.querySelector('input[placeholder="规格类型1"]') ||
                         boxes.length!==1 || el.control!==boxes[0])return 'changed';
                      const box=boxes[0];
                      if(box.checked)return 'already_checked';
                      if(box.matches(':disabled') || el.closest('[aria-disabled="true"],[data-disabled="true"]'))return 'disabled';
                      if(!el.getClientRects().length || getComputedStyle(el).visibility!=='visible')return 'hidden';
                      const r=el.getBoundingClientRect();
                      const x=(Math.max(0,r.left)+Math.min(innerWidth,r.right))/2;
                      const y=(Math.max(0,r.top)+Math.min(innerHeight,r.bottom))/2;
                      const hit=document.elementFromPoint(x,y);
                      if(!hit || !(el.contains(hit)||box===hit))return 'covered';
                      el.click();return 'clicked';
                    }''', timeout=action_timeout_ms)
                if state not in {'clicked', 'already_checked'}:
                    descriptions = {'covered': '按钮被其他元素遮挡', 'disabled': '按钮已禁用',
                                    'hidden': '按钮不可见', 'changed': '按钮或复选框已经变化'}
                    raise ToolError('FILL_SPEC_IMAGE_TOGGLE_BLOCKED', descriptions.get(state, '按钮未能点击'))
                clicked = state == 'clicked'
                if clicked:
                    page.wait_for_timeout(1000)
            stage = 'verify_toggle'
            deadline = time.monotonic() + action_timeout_ms / 1000
            while not (checkbox.count() == 1 and checkbox.is_checked()):
                if time.monotonic() >= deadline:
                    raise ToolError('FILL_SPEC_IMAGE_TOGGLE_UNCHECKED', '点击后“添加图片”仍未勾选。')
                page.wait_for_timeout(100)
            stage = 'wait_image_inputs'
            deadline = time.monotonic() + action_timeout_ms / 1000
            while block.locator('input[type="file"]').count() < expected_count:
                if time.monotonic() >= deadline:
                    raise ToolError('FILL_SPEC_IMAGE_INPUTS_PENDING', '已勾选“添加图片”，但规格图片输入框尚未全部出现。')
                page.wait_for_timeout(100)
            # Re-read after controls mount, rather than assuming the earlier
            # checkbox click survived a React rebuild.
            if checkbox.count() != 1 or not checkbox.is_checked():
                raise ToolError('FILL_SPEC_IMAGE_TOGGLE_UNCHECKED', '图片输入框出现后，添加图片的勾选状态发生变化。')
            report['attempts'].append({'attempt': attempt, 'action': stage, 'status': 'ready',
                                       'clicked': clicked, 'elapsed_seconds': round(time.monotonic()-started, 2)})
            report.update(status='ready', attempt_count=attempt, checked=True,
                          file_input_count=block.locator('input[type="file"]').count())
            for key in ('failed_action', 'error_code', 'reason'):
                report.pop(key, None)
            return report
        except (ToolError, PlaywrightTimeoutError) as error:
            code = getattr(error, 'code', 'FILL_SPEC_IMAGE_TIMEOUT')
            report['attempts'].append({'attempt': attempt, 'action': stage, 'status': 'failed',
                                       'error_code': code, 'error_message': str(error),
                                       'elapsed_seconds': round(time.monotonic()-started, 2)})
            report.update(attempt_count=attempt, failed_action=stage, error_code=code,
                          reason=f'“添加图片”入口在“{actions[stage]}”时失败（已尝试{attempt}次）：{error}')
            print(f'规格图片入口：第{attempt}/3次在“{actions[stage]}”时失败：{error}', flush=True)
            if attempt < 3:
                page.wait_for_timeout(1000)
    return report


def fill_spec_images(page, prepared, progress=None, *, timeout_seconds=20, action_timeout_ms=3000):
    selected = 0
    toggle = None

    def pending(reason, code='FILL_SPEC_IMAGE_CONTROL'):
        report = {'status': 'pending', 'selected_file_count': selected,
                  'preview_verified': False, 'reason': reason, 'error_code': code}
        if toggle is not None:
            report['toggle'] = toggle
        print(f'规格图片待处理：{reason} 继续填写价格和库存。', flush=True)
        if progress:
            progress(dict(report))
        return report

    try:
        mapping = image_mapping(prepared)
    except ToolError as error:
        return pending(str(error), error.code)
    toggle = enable_spec_images(page, len(mapping), action_timeout_ms)
    if toggle['status'] != 'ready':
        folder = diagnostic_folder(Path(__file__).resolve().parent.parent/'data/merchant-step1')
        try:
            write_json(folder/'spec-image-toggle-failure.json', {'goods_id': prepared.get('goods_id'), **toggle})
        except OSError as error:
            print(f'规格图片入口诊断未能写入：{type(error).__name__}', flush=True)
        return pending(toggle['reason'], toggle['error_code'])
    baseline = {}
    for value, url in mapping.items():
        try:
            container = image_container(page, value, require_file_input=True)
        except ToolError as error:
            return pending(str(error), error.code)
        baseline[value] = {image['src'] for image in container.evaluate(IMAGE_STATE)['images']}
        try:
            container.locator('input[type="file"]').set_input_files(prepared['files'][url], timeout=action_timeout_ms)
        except PlaywrightTimeoutError:
            return pending(f'规格“{value}”选择图片超时，规格图片尚未完成。', 'FILL_SPEC_IMAGE_TIMEOUT')
        selected += 1
        print(f'规格图片：已选择{selected}/{len(mapping)}，对应“{value}”。', flush=True)
    report = verify_spec_images(page, prepared, baseline=baseline, timeout_seconds=timeout_seconds, progress=progress)
    report['selected_file_count'] = selected
    report['toggle'] = toggle
    return report
