"""Upload authorized product image bytes through the merchant's native uploader.

No form edits, draft writes, cookie exports, or fabricated upload credentials.
The caller supplies the current merchant page with its native runtime attached.
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import urllib.request
from urllib.parse import parse_qs, urlsplit

from .assets import SafeRedirect, check_image_url, image_extension


def product_image_urls(product):
    return list(dict.fromkeys([
        *product['main_images'], *product['detail_images'],
        *(sku['image_url'] for sku in product['skus']),
    ]))


def validate_merchant_image(image):
    if not isinstance(image, dict) or not image.get('url'):
        raise ValueError('缺少商家图片上传结果。')


def load_image_bytes(url, assets, hosts):
    asset = assets.get(url)
    if asset and Path(asset['path']).is_file():
        data = Path(asset['path']).read_bytes()
        if hashlib.sha256(data).hexdigest() != asset['sha256']:
            raise ValueError('本机图片校验不一致，未上传。')
    else:
        check_image_url(url, hosts)
        opener = urllib.request.build_opener(SafeRedirect(hosts))
        request = urllib.request.Request(url, headers={'User-Agent': 'PddDraftTool/0.1 (authorized asset upload)'})
        with opener.open(request, timeout=20) as response:
            if not response.headers.get('Content-Type', '').lower().startswith('image/'):
                raise ValueError('来源图片返回非图片内容，未上传。')
            data = response.read(3 * 1024 * 1024 + 1)
    if len(data) > 3 * 1024 * 1024:
        raise ValueError('图片超过商家页面3MiB限制，未上传。')
    extension = image_extension(data)
    if extension not in ('.jpg', '.png'):
        raise ValueError('商家图片上传目前仅支持JPEG/PNG，未自动转换。')
    return data, extension


def prepare_shop_images(page, product, store_name, database, cache_path, hosts, progress=print):
    """Map every source URL to an uploaded merchant asset, reusing verified bytes."""
    cache_path = Path(cache_path)
    database = Path(database)
    commit_id = parse_qs(urlsplit(page.url).query).get('id', [''])[0]
    if not commit_id.isdigit():
        raise ValueError('没有当前草稿编号，未上传图片。')
    scope = {'store': store_name, 'goods_commit_id': commit_id}
    cached = {'scope': scope, 'images': {}}
    if cache_path.exists():
        cached = json.loads(cache_path.read_text(encoding='utf-8'))
        if cached.get('scope') != scope:
            raise ValueError('图片上传缓存的店铺或草稿编号不符，未复用。')
    assets = {}
    if database.is_file():
        with sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            assets = {row['url']: dict(row) for row in db.execute(
                'SELECT url,path,sha256 FROM assets WHERE goods_id=?', (str(product['goods_id']),))}
    script = (Path(__file__).resolve().parents[1] / 'tools' / 'http_draft_upload_image.js').read_text(encoding='utf-8')
    urls = product_image_urls(product)
    images = {}
    for index, url in enumerate(urls, 1):
        data, extension = load_image_bytes(url, assets, hosts)
        digest = hashlib.sha256(data).hexdigest()
        image = cached['images'].get(digest)
        if image is None:
            progress(f'商家图片：上传 {index}/{len(urls)}。')
            image = page.evaluate(script, {
                'base64': base64.b64encode(data).decode('ascii'),
                'name': digest + extension, 'mime': 'image/png' if extension == '.png' else 'image/jpeg',
            })
            validate_merchant_image(image)
            cached['images'][digest] = {'url': image['url'], 'file_id': image.get('file_id')}
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding='utf-8')
            temporary.replace(cache_path)
        else:
            validate_merchant_image(image)
            progress(f'商家图片：复用 {index}/{len(urls)}。')
        images[url] = {'url': image['url'], 'file_id': image.get('file_id')}
    return images
