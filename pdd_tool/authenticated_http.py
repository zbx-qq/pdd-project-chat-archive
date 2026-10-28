"""Read the public product URL with the user's authorized local login cookies.

Cookies are scoped to mobile.yangkeduo.com and stay in memory. No daily-profile
database decryption, browser restart, anti-bot signatures or merchant requests.
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .browser_attach import connected_browser
from .core import ToolError, id_from_navigation, now, parse_link, validate_url, write_json
from .http_probe import VisibleText
from .product_session import normalize_product_state


HOST = "mobile.yangkeduo.com"
USER_AGENT = "PddDraftTool/0.1 (authorized local-session product read)"
BODY_LIMIT = 2 * 1024 * 1024


def chrome_advertises_debugging():
    """Only test for the browser's public connection advertisement, not cookies."""
    local = os.environ.get("LOCALAPPDATA")
    return bool(local and (Path(local) / "Google/Chrome/User Data/DevToolsActivePort").is_file())


def discover_chrome_endpoint():
    """Only read Chrome's declared debugging port, never scan local ports."""
    if os.name != "nt":
        return None
    if chrome_advertises_debugging():
        return "chrome"
    command = r'''$ports = @(Get-CimInstance Win32_Process -Filter "Name='chrome.exe'" | ForEach-Object {
      $line = $_.CommandLine
      if ($line -and $line -notmatch '--type=' -and $line -match '--remote-debugging-port(?:=|\s+)(\d+)') {
        $port = [int]$Matches[1]
        if ($port -gt 0 -and $port -le 65535) { $port }
      }
    }); ConvertTo-Json -InputObject $ports -Compress'''
    try:
        result = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if result.returncode:
            return None
        ports = sorted(set(json.loads(result.stdout or "[]")))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if len(ports) > 1:
        raise ToolError("CDP_ENDPOINT_AMBIGUOUS", "发现多个Chrome调试端口，请用--cdp-url明确指定；没有擅自连接。")
    return f"http://127.0.0.1:{ports[0]}" if ports else None


def wait_for_chrome_endpoint(seconds, progress=print):
    """Wait for Chrome's normal user-controlled switch; never enable it ourselves."""
    if not 0 <= seconds <= 900:
        raise ToolError("CONNECT_WAIT_INVALID", "等待连接时间必须在0至900秒之间。")
    endpoint = discover_chrome_endpoint()
    if endpoint or not seconds:
        return endpoint
    progress("等待原Chrome开放连接：在chrome://inspect/#remote-debugging勾选允许远程调试；随后若弹出连接提示，请点允许。")
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if chrome_advertises_debugging():
            return "chrome"
        time.sleep(min(1, max(0, deadline-time.monotonic())))
    return None


def cookies_from_chrome(endpoint, url):
    """Use only the one browser context with an already-open product origin."""
    parse_link(url)
    with connected_browser(endpoint) as browser:
        candidates = []
        for context in browser.contexts:
            if any(urlsplit(page.url).scheme == "https" and urlsplit(page.url).hostname == HOST
                   for page in context.pages):
                candidates.append(context)
        if len(candidates) != 1:
            raise ToolError("COOKIE_CONTEXT_AMBIGUOUS", "没有找到唯一的拼多多商品页会话；请保留目标商品页，不读取其他账号会话。")
        # Playwright itself scopes the read by URL. Do not enumerate all cookies.
        try:
            return candidates[0].cookies([url])
        except Exception:
            raise ToolError("COOKIE_READ_FAILED", "无法读取目标商品页会话；没有输出Cookie或浏览器错误详情。") from None


def cookies_from_file(path):
    """Read an explicitly selected state/export file, never Chrome's databases."""
    try:
        source = Path(path)
        if source.stat().st_size > 4 * 1024 * 1024:
            raise ToolError("COOKIE_FILE_INVALID", "本地会话文件过大。")
        content = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        raise ToolError("COOKIE_FILE_INVALID", "本地会话文件不存在或不是有效JSON；没有读取Chrome加密数据库。") from None
    cookies = content.get("cookies") if isinstance(content, dict) else content
    if not isinstance(cookies, list):
        raise ToolError("COOKIE_FILE_INVALID", "会话文件需要cookies列表或Playwright storage_state格式。")
    return cookies


def scoped_cookie_jar(cookies, url, timestamp=None):
    """Honor host, path, expiry and secure flags; never use a flat Cookie header."""
    parsed = validate_url(url)
    timestamp = time.time() if timestamp is None else timestamp
    policy = http.cookiejar.DefaultCookiePolicy(strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain)
    jar = http.cookiejar.CookieJar(policy)
    for source in cookies:
        if not isinstance(source, dict):
            raise ToolError("COOKIE_INVALID", "Cookie项结构不正确，未输出其内容。")
        domain = source.get("domain", "")
        if not isinstance(domain, str) or not domain:
            continue
        host_domain = domain.lstrip(".").lower()
        is_domain = domain.startswith(".") and not source.get("hostOnly", False)
        matches = parsed.hostname == host_domain or (is_domain and parsed.hostname.endswith("." + host_domain))
        if not matches:
            continue
        path = source.get("path") or "/"
        if not isinstance(path, str) or not path.startswith("/"):
            raise ToolError("COOKIE_INVALID", "Cookie路径不合法。")
        request_path = parsed.path or "/"
        if not (request_path == path or request_path.startswith(path if path.endswith("/") else path + "/")):
            continue
        expiry = source.get("expires", source.get("expirationDate", -1))
        try:
            expiry = float(expiry) if expiry is not None else -1
            if not (-1 <= expiry < float("inf")):
                raise ValueError()
        except (TypeError, ValueError):
            raise ToolError("COOKIE_INVALID", "Cookie有效期格式不合法。") from None
        if expiry >= 0 and expiry <= timestamp:
            continue
        if source.get("partitionKey"):
            raise ToolError("COOKIE_PARTITION_UNSUPPORTED", "该会话含分区Cookie，普通HTTP模式未适配，未擅自移除分区限制。")
        name, value = source.get("name"), source.get("value")
        if not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise ToolError("COOKIE_INVALID", "Cookie名称格式不合法。")
        if not isinstance(value, str) or any(char in value for char in "\r\n\t;"):
            raise ToolError("COOKIE_INVALID", "Cookie值格式不合法；未修改或输出该值。")
        jar.set_cookie(http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain.lower(), domain_specified=is_domain, domain_initial_dot=domain.startswith("."),
            path=path, path_specified=True, secure=bool(source.get("secure", True)),
            expires=int(expiry) if expiry >= 0 else None, discard=expiry < 0,
            comment=None, comment_url=None, rest={"HttpOnly": None} if source.get("httpOnly") else {}, rfc2109=False))
    if not len(jar):
        raise ToolError("LOCAL_COOKIES_UNAVAILABLE", "没有适用于该商品地址的有效本地Cookie；未退回匿名请求。")
    return jar


def load_local_login(url, endpoint=None, state_file=None):
    """Choose a truthful source. Never silently start a logged-out browser."""
    if endpoint and state_file:
        raise ToolError("LOGIN_SOURCE_AMBIGUOUS", "--cdp-url和--session-file只能选一个。")
    if state_file:
        return scoped_cookie_jar(cookies_from_file(state_file), url), "selected_session_file"
    endpoint = endpoint or discover_chrome_endpoint()
    if endpoint:
        return scoped_cookie_jar(cookies_from_chrome(endpoint, url), url), "existing_chrome_cdp"
    raise ToolError("LOCAL_LOGIN_SOURCE_REQUIRED", "当前Chrome没有可连接的调试端口。普通窗口能打开商品，但脚本还未接上它；不会改用旧Cookie文件或另建浏览器会话。")


class ProductRedirectGuard(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def __init__(self):
        super().__init__()
        self.last_status = None
        self.goods_id = None

    def redirect_request(self, request, fp, code, msg, headers, newurl):
        self.last_status = code
        parsed = validate_url(newurl)
        self.goods_id = id_from_navigation(newurl) or self.goods_id
        if any(word in parsed.path.lower() for word in ("login", "captcha", "verify", "risk")):
            raise ToolError("LOGIN_OR_SECURITY_REQUIRED", "HTTP请求被跳转到登录或安全校验页面，已停止。")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def response_product_state(body, content_type):
    """Parse JSON literals only. Never evaluate page scripts or request APIs."""
    payload = None
    if "json" in content_type.lower():
        try:
            payload = json.loads(body)
        except ValueError:
            pass
    else:
        marker = re.search(r"window\.rawData\s*=\s*", body)
        if marker:
            try:
                payload, _ = json.JSONDecoder().raw_decode(body[marker.end():])
            except ValueError:
                pass
    if not isinstance(payload, dict):
        return {"goods": None, "need_login": None}
    initial = payload.get("store", {}).get("initDataObj") if isinstance(payload.get("store"), dict) else None
    if not isinstance(initial, dict):
        initial = payload
    return {"goods": initial.get("goods"), "need_login": initial.get("needLogin")}


def _redact_known_values(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[登录凭据已隐藏]")
        return value
    if isinstance(value, list):
        return [_redact_known_values(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _redact_known_values(item, secrets) for key, item in value.items()}
    return value


def fetch_product(store, url, jar, source):
    """One ordinary GET. No merchant access, challenge retries or image download."""
    link = store.add_link(url, "external")
    directory = store.root / "evidence" / f"{time.time_ns()}-authenticated-http"
    directory.mkdir(parents=True)
    guard = ProductRedirectGuard()
    opener = urllib.request.build_opener(guard, urllib.request.HTTPCookieProcessor(jar))
    result = {"time": now(), "mode": "authenticated_http", "status": "not_requested",
              "cookie_source": source, "applicable_cookie_count": len(jar),
              "cookie_values_written_to_evidence": False, "initial_get_attempts": 0, "product": None,
              "full_collection_verified": False, "evidence_path": str(directory),
              "response_body_saved": False, "merchant_request_performed": False,
              "images_downloaded": False, "draft_save_performed": False}
    # Only substantial secret values are scrubbed from response-derived fields;
    # trivial preference values such as "1" are not authentication secrets.
    secrets = [cookie.value for cookie in jar if len(cookie.value) >= 8]
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/json"})
        result["initial_get_attempts"] = 1
        try:
            response = opener.open(request, timeout=20)
        except urllib.error.HTTPError as error_response:
            response = error_response
        with response:
            result["http_status"] = response.code
            final_url = response.geturl()
            validate_url(final_url)
            result["resolved_goods_id"] = id_from_navigation(final_url) or link["goods_id"] or guard.goods_id
            result["final_path"] = urlsplit(final_url).path
            if link["goods_id"] and result["resolved_goods_id"] != link["goods_id"]:
                raise ToolError("PRODUCT_ID_MISMATCH", "跳转后的商品ID与输入链接不一致，未保存商品。")
            if any(word in result["final_path"].lower() for word in ("login", "captcha", "verify", "risk")):
                raise ToolError("LOGIN_OR_SECURITY_REQUIRED", "HTTP返回登录或安全校验页面，已停止。")
            content_type = response.headers.get("Content-Type", "")
            charset = response.headers.get_content_charset() or "utf-8"
            data = response.read(BODY_LIMIT + 1)
        result["received_bytes"] = len(data)
        result["response_sha256"] = hashlib.sha256(data).hexdigest()
        if result["http_status"] in {401, 403, 429}:
            raise ToolError("ACCESS_RESTRICTED", "平台拒绝访问或限流，已停止，不更换Cookie重试。")
        if result["http_status"] != 200:
            raise ToolError("HTTP_ERROR", "没有收到HTTP 200商品响应。")
        if len(data) > BODY_LIMIT:
            raise ToolError("RESPONSE_TOO_LARGE", "响应超过2MiB限制，未继续读取。")
        try:
            text = data.decode(charset, errors="replace")
        except LookupError:
            text = data.decode("utf-8", errors="replace")
        visible = VisibleText()
        if "html" in content_type.lower():
            visible.feed(text)
        result["page_title"] = "".join(visible.title).strip() or None
        visible_text = "\n".join(visible.text)
        if any(marker in visible_text for marker in ("请完成验证", "安全验证", "人机验证", "访问过于频繁", "验证码验证")):
            raise ToolError("SECURITY_CHALLENGE", "响应要求安全校验，已停止。")
        state = response_product_state(text, content_type)
        result["server_login_required"] = state["need_login"]
        product = normalize_product_state(state, result["resolved_goods_id"])
        product["collection_method"] = "authenticated_http_product_state_candidate_v1"
        secrets += [cookie.value for cookie in jar if len(cookie.value) >= 8]
        product = _redact_known_values(product, secrets)
        # Candidate mapping remains unverified and cannot enter draft writes.
        store.save_product(product, directory)
        store.resolve(link["id"], product["goods_id"], "partial", "本地登录HTTP候选数据；缺失字段保持为空，尚未通过草稿验收。")
        result.update(status="partial_product_read", product=product,
                      resolved_goods_id=product["goods_id"], missing=product["missing"])
    except ToolError as error:
        result.update(status="stopped", reason_code=error.code, reason=str(error))
        if guard.last_status is not None and "http_status" not in result:
            result["http_status"] = guard.last_status
        store.resolve(link["id"], None, "blocked", error.code)
    except (OSError, urllib.error.URLError, ValueError) as error:
        result.update(status="stopped", reason_code=type(error).__name__, reason="HTTP读取失败，未输出请求头、响应头或凭据。")
        store.resolve(link["id"], None, "blocked", type(error).__name__)
    finally:
        secrets += [cookie.value for cookie in jar if len(cookie.value) >= 8]
        result = _redact_known_values(result, secrets)
        write_json(directory / "result.json", result)
        store.event("authenticated-http", result["status"], link_id=link["id"],
                    cookie_source=source, cookie_count=result["applicable_cookie_count"],
                    reason_code=result.get("reason_code"))
    return result
