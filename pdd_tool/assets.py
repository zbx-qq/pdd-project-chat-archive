from __future__ import annotations

import hashlib
import ipaddress
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from .core import ToolError, now


def check_image_url(url, hosts):
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username or parsed.password
            or parsed.port not in (None, 443)):
        raise ToolError("ASSET_HOST", "图片主机未在显式白名单中，或不是HTTPS地址。")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise ToolError("ASSET_DNS", "图片主机DNS解析失败。") from None
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ToolError("ASSET_NETWORK", "拒绝私网或本机图片地址。")


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts):
        super().__init__()
        self.hosts = hosts

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        check_image_url(newurl, self.hosts)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def image_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise ToolError("NOT_IMAGE", "响应并非支持的位图，可能是登录或拦截页；未保存为图片。")


def download_assets(store, goods_id, hosts, max_bytes=20 * 1024 * 1024):
    store.require_rights(goods_id)
    product = store.product(goods_id)
    products = [product]
    row = store.db.execute("SELECT edited_json FROM products WHERE goods_id=?", (goods_id,)).fetchone()
    if row and row["edited_json"]:
        import json
        products.append(json.loads(row["edited_json"]))
    urls = list(dict.fromkeys(url for item in products for key in ("main_images", "detail_images", "sku_images")
                             for url in (item.get(key) or [])))
    urls = list(dict.fromkeys(urls + [sku['image_url'] for item in products for sku in item.get('skus') or [] if sku.get('image_url')]))
    if not urls:
        raise ToolError("IMAGES_MISSING", "未采集到图片地址。")
    opener = urllib.request.build_opener(SafeRedirect(hosts))
    directory = store.root / "images" / goods_id
    directory.mkdir(parents=True, exist_ok=True)
    results = []
    for url in urls:
        check_image_url(url, hosts)
        existing = store.db.execute("SELECT * FROM assets WHERE goods_id=? AND url=?", (goods_id, url)).fetchone()
        if existing and Path(existing["path"]).is_file() and hashlib.sha256(Path(existing["path"]).read_bytes()).hexdigest() == existing["sha256"]:
            results.append({"url": url, "path": existing["path"], "status": "cached"})
            continue
        for attempt in range(1, 4):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": "PddDraftTool/0.1 (authorized asset download)"})
                with opener.open(request, timeout=20) as response:
                    if not response.headers.get("Content-Type", "").lower().startswith("image/"):
                        raise ToolError("NOT_IMAGE", "图片下载返回非图片Content-Type。")
                    data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ToolError("IMAGE_TOO_LARGE", "图片超过20MiB限制。")
                sha = hashlib.sha256(data).hexdigest()
                destination = directory / (sha + image_extension(data))
                temporary = destination.with_suffix(".part")
                temporary.write_bytes(data)
                temporary.replace(destination)
                store.db.execute("INSERT OR REPLACE INTO assets VALUES(?,?,?,?)", (goods_id, url, str(destination), sha))
                store.db.commit()
                results.append({"url": url, "path": str(destination), "status": "downloaded"})
                store.event("download", "OK", goods_id=goods_id, asset_sha256=sha)
                break
            except urllib.error.HTTPError as exc:
                if exc.code not in (500, 502, 503, 504) or attempt == 3:
                    store.event("download", "HTTP_ERROR", goods_id=goods_id, status=exc.code)
                    raise ToolError("ASSET_HTTP", f"图片返回HTTP {exc.code}，停止；已完成图片保留。") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 3:
                    store.event("download", "TRANSPORT_FAILED", goods_id=goods_id)
                    raise ToolError("ASSET_TRANSPORT", "图片下载重试后仍失败；已完成图片保留。") from None
            store.event("download", "READ_RETRY", goods_id=goods_id, attempt=attempt)
            time.sleep(min(2 ** attempt, 4))
    return results
