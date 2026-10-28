"""User-run SKU image uploads, with per-option preview verification."""
from __future__ import annotations

import time

from .core import ToolError


IMAGE_STATE = r'''root=>({
  images:Array.from(root.querySelectorAll('img')).map(el=>({
    src:el.currentSrc||el.src||'', complete:el.complete,
    width:el.naturalWidth,height:el.naturalHeight,
    visible:!!el.getClientRects().length&&getComputedStyle(el).visibility==='visible'
  })),
  text:(root.innerText||'').slice(0,400),
  file_input_count:root.querySelectorAll('input[type="file"]').length
})'''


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


def image_container(page, value):
    field = page.locator('input[placeholder="规格类型1"]')
    block = page.locator('.goods-spec-row').filter(has=field)
    if block.count() != 1:
        raise ToolError('FILL_SPEC_IMAGE_AMBIGUOUS', '没有唯一的首规格行。')
    options = block.locator('input[placeholder="请输入规格名称"]')
    observed = options.evaluate_all('els=>els.map(el=>el.value)')
    if observed.count(value) != 1:
        raise ToolError('FILL_SPEC_IMAGE_AMBIGUOUS', f'规格“{value}”没有唯一的图片对应项。')
    option = options.nth(observed.index(value))
    container = option.locator('xpath=ancestor::div[count(.//input[@placeholder="请输入规格名称"])=1 and .//input[@type="file"]][1]')
    if container.count() != 1 or container.locator('input[type="file"]').count() != 1:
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
    stable_since = None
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
        stable_since = (stable_since if stable_since is not None else time.monotonic()) if ready else None
        if stable_since is not None and time.monotonic()-stable_since >= 0.6:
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


def fill_spec_images(page, prepared, progress=None, *, timeout_seconds=20):
    try:
        mapping = image_mapping(prepared)
    except ToolError as error:
        return {'status': 'pending', 'preview_verified': False, 'reason': str(error)}
    field = page.locator('input[placeholder="规格类型1"]')
    block = page.locator('.goods-spec-row').filter(has=field)
    checkbox = block.locator('.goods-spec-check input[type="checkbox"]')
    if block.count() != 1 or checkbox.count() != 1:
        return {'status': 'pending', 'preview_verified': False, 'reason': '未找到首规格的添加图片控件。'}
    if not checkbox.is_checked():
        label = block.locator('.goods-spec-check label').filter(has_text='添加图片')
        if label.count() != 1:
            return {'status': 'pending', 'preview_verified': False, 'reason': '添加规格图片按钮不唯一。'}
        label.click()
        deadline = time.monotonic() + 3
        while block.locator('input[type="file"]').count() < len(mapping) and time.monotonic() < deadline:
            page.wait_for_timeout(100)
    selected = 0
    baseline = {}
    for value, url in mapping.items():
        try:
            container = image_container(page, value)
        except ToolError as error:
            return {'status': 'pending', 'selected_file_count': selected, 'preview_verified': False, 'reason': str(error)}
        baseline[value] = {image['src'] for image in container.evaluate(IMAGE_STATE)['images']}
        container.locator('input[type="file"]').set_input_files(prepared['files'][url])
        selected += 1
        print(f'规格图片：已选择{selected}/{len(mapping)}，对应“{value}”。', flush=True)
    report = verify_spec_images(page, prepared, baseline=baseline, timeout_seconds=timeout_seconds, progress=progress)
    report['selected_file_count'] = selected
    return report
