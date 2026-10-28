"""Attach to an explicitly supplied local Chrome debugging endpoint.

No port scanning, process restart, profile access, credential extraction, or
closing existing pages. The caller must use an already enabled endpoint.
"""
from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .core import ToolError, parse_link


def open_local_chrome(executable, target_url):
    """Normal Chrome invocation: Chrome owns profile/window selection and lifetime.

    No temporary profile, incognito flag, Playwright launch or new context. When
    Chrome is already running it normally forwards this URL to that instance.
    Opening a URL alone does not establish an automation connection.
    """
    parse_link(target_url)
    return _invoke_normal_chrome(executable, target_url)


def open_chrome_connection_settings(executable):
    """Show Chrome's own switch. Only the user may approve incoming debugging."""
    return _invoke_normal_chrome(executable, "chrome://inspect/#remote-debugging")


def _invoke_normal_chrome(executable, target_url):
    path = Path(executable)
    if not path.is_absolute() or not path.is_file():
        raise ToolError("BROWSER_EXECUTABLE_MISSING", "本机Chrome路径不存在。")
    try:
        process = subprocess.Popen([str(path), target_url], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   shell=False)
    except OSError:
        raise ToolError("LOCAL_CHROME_OPEN_FAILED", "调用本机Chrome失败，未改用其他浏览器或独立资料。") from None
    return {"local_chrome_open_requested": True, "chrome_launcher_pid": process.pid,
            "existing_browser_connected": False, "independent_profile_created": False,
            "browser_profile_selection": "chrome_default_not_verified"}


def validate_local_endpoint(endpoint):
    # Playwright 1.64 resolves this local channel using Chrome's own
    # DevToolsActivePort advertisement, including the Chrome 144+ consent flow.
    if endpoint == "chrome":
        return endpoint
    try:
        parsed = urlsplit(endpoint)
        valid = (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                 and parsed.port is not None and not parsed.username and not parsed.password
                 and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ToolError("CDP_ENDPOINT_INVALID", "连接地址必须是明确的本机HTTP调试地址，例如http://127.0.0.1:9222。")
    return endpoint


def select_product_page(browser, target_url):
    target = parse_link(target_url)
    candidates = []
    for context in browser.contexts:
        for page in context.pages:
            parts = urlsplit(page.url)
            if parts.scheme != "https" or parts.hostname != "mobile.yangkeduo.com":
                continue
            if parts.path not in {"/goods.html", "/goods1.html", "/goods2.html"}:
                continue
            params = parse_qs(parts.query)
            matched = ((target["goods_id"] and params.get("goods_id") == [target["goods_id"]])
                       or (target["share_code"] and params.get("ps") == [target["share_code"]]))
            if matched:
                candidates.append(page)
    if not candidates:
        raise ToolError("CDP_TARGET_PAGE_NOT_FOUND", "连接中没有唯一匹配该链接的商品页；没有改动其他标签。")
    if len(candidates) != 1:
        raise ToolError("CDP_TARGET_PAGE_AMBIGUOUS", "同一商品有多个匹配标签，未擅自选择。")
    return candidates[0]


@contextlib.contextmanager
def connected_browser(endpoint):
    validate_local_endpoint(endpoint)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ToolError("PLAYWRIGHT_MISSING", "请使用项目.venv运行此脚本，或先安装Playwright。") from None
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=60000, no_defaults=True)
        except Exception:
            raise ToolError("CDP_CONNECTION_FAILED", "未连接到原Chrome。请在chrome://inspect/#remote-debugging开启本次浏览器的远程调试，并在Chrome询问连接许可时点允许；不需要重启或重新登录。") from None
        # Exiting Playwright disconnects this client. Never invoke browser.close,
        # context.close or page.close on a browser owned by the user.
        yield browser


@contextlib.contextmanager
def existing_product_page(endpoint, target_url):
    parse_link(target_url)
    with connected_browser(endpoint) as browser:
        yield select_product_page(browser, target_url)
