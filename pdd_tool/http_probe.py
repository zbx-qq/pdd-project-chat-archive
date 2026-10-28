"""One ordinary public-product GET; no merchant endpoints, sessions or evasion.

This is an access diagnostic, not a product collector or proof of HTTP draft support.
"""
from __future__ import annotations

import hashlib
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urlparse

from .core import ToolError, id_from_navigation, now, validate_url, write_json


class PublicProductRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        # Never follow a public-product redirect into the restricted merchant origin.
        validate_url(newurl, ("mobile.yangkeduo.com",))
        return super().redirect_request(request, fp, code, msg, headers, newurl)


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = 0
        self.in_title = False
        self.title = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        if not self.hidden and data.strip():
            self.text.append(data.strip())


def public_login_signal(html):
    """Inspect a directly supplied JSON value only; never execute page JavaScript."""
    marker = re.search(r"window\.rawData\s*=\s*", html)
    if not marker:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(html[marker.end():])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("store"), dict):
        return None
    initial = data["store"].get("initDataObj")
    if not isinstance(initial, dict) or type(initial.get("needLogin")) is not bool:
        return None
    return initial["needLogin"]


def probe_public_product(store, link_id):
    row = store.db.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
    if not row:
        raise ToolError("LINK_NOT_FOUND", "链接记录不存在。")
    validate_url(row["original_url"], ("mobile.yangkeduo.com",))
    directory = store.root / "evidence" / f"{time.time_ns()}-http-link-{link_id}"
    directory.mkdir(parents=True)
    result = {"time": now(), "link_id": link_id, "source": row["source"], "original_url": row["original_url"],
              "method": "GET", "initial_get_attempts": 0, "credentials_used": False,
              "api_used": False, "merchant_request_performed": False, "draft_save_performed": False,
              "product_collection_verified": False, "evidence_path": str(directory),
              "missing_product_fields": ["title", "main_images", "detail_images", "sku_images", "specs",
                                         "single_price", "group_price", "stock", "category_attributes"],
              "note": "单次公共商品HTTP访问诊断；HTTP 200或收到HTML均不等于商品采集成功。"}
    opener = urllib.request.build_opener(PublicProductRedirect())
    request = urllib.request.Request(row["original_url"], method="GET",
                                     headers={"User-Agent": "PddDraftTool/0.1 (public access diagnostic)"})
    try:
        result["initial_get_attempts"] = 1
        try:
            response = opener.open(request, timeout=20)
        except urllib.error.HTTPError as error_response:
            response = error_response
        with response:
            final_url = response.geturl()
            validate_url(final_url, ("mobile.yangkeduo.com",))
            result["http_status"] = response.code
            result["content_type"] = response.headers.get("Content-Type", "")
            result["final_path"] = urlparse(final_url).path
            result["navigation_goods_id"] = id_from_navigation(final_url)
            data = response.read(2 * 1024 * 1024 + 1)
            charset = response.headers.get_content_charset() or "utf-8"
        result["received_bytes"] = len(data)
        if len(data) > 2 * 1024 * 1024:
            result["status"] = "response_size_limit"
        else:
            # Keep the actual received bytes locally; never save Cookie/Set-Cookie headers.
            (directory / "response-body.bin").write_bytes(data)
            result["response_sha256"] = hashlib.sha256(data).hexdigest()
            parser = VisibleText()
            login_signal = None
            if "html" in result["content_type"].lower():
                try:
                    html = data.decode(charset, errors="replace")
                except LookupError:
                    html = data.decode("utf-8", errors="replace")
                parser.feed(html)
                login_signal = public_login_signal(html)
            result["server_login_required"] = login_signal
            result["page_title"] = "".join(parser.title).strip()[:200] or None
            visible = "\n".join(parser.text)
            (directory / "visible-text.txt").write_text(visible, encoding="utf-8")
            path = result["final_path"].lower()
            markers = [marker for marker in ("请完成验证", "安全验证", "人机验证", "访问过于频繁", "验证码") if marker in visible]
            result["visible_restriction_markers"] = markers
            if result["http_status"] in (401, 403, 429):
                result["status"] = "http_access_restricted"
            elif login_signal is True or any(part in path for part in ("login", "captcha", "verify", "risk")) or markers:
                result["status"] = "login_or_security_required"
            elif result["http_status"] != 200:
                result["status"] = "http_error"
            else:
                result["status"] = "response_received_content_unverified"
    except ToolError as exc:
        result.update(status="navigation_stopped", error_code=exc.code)
    except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
        # Exception messages can contain redirected URLs. Keep only the error class.
        result.update(status="transport_failed", error_code=type(exc).__name__)
    finally:
        write_json(directory / "probe.json", result)
        write_json(store.root / "last-http-probe.json", result)
        store.event("http-probe", result.get("status", "unexpected_failure"), link_id=link_id,
                    http_status=result.get("http_status"), evidence_path=str(directory), credentials_used=False)
    return result
