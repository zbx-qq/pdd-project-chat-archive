"""Official gateway foundation, based on the API guide supplied by the user.

No draft creation or publication is exposed by this module. Business response
mapping and live application permissions remain unverified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .core import ToolError


GATEWAY = "https://gw-api.pinduoduo.com/api/router"
PUBLIC_KEYS = frozenset({"type", "client_id", "timestamp", "sign", "data_type", "access_token", "version", "client_secret"})
# Names confirmed in the supplied merchant guide/catalog. These are reads only.
READ_METHODS = frozenset({
    "pdd.goods.information.get", "pdd.goods.detail.get", "pdd.goods.list.get",
    "pdd.goods.skus.get", "pdd.goods.authorization.cats", "pdd.goods.cats.get",
    "pdd.goods.cat.rule.get", "pdd.goods.spec.get",
    "pdd.goods.logistics.template.get", "pdd.one.express.cost.template",
    "pdd.goods.commit.detail.get", "pdd.goods.commit.list.get", "pdd.goods.commit.status.get",
})


def scalar(value):
    if isinstance(value, str):
        return value
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    # Nested JSON fields require their specific API schema. Do not guess serialization.
    raise ToolError("API_PARAMETER_TYPE", "参数仅接受字符串、整数和布尔值；复杂参数需按具体接口文档序列化为字符串。")


def sign_parameters(parameters, client_secret):
    if not isinstance(client_secret, str) or not client_secret:
        raise ToolError("API_SECRET_MISSING", "缺少应用密钥，请在本机配置。")
    if any(not isinstance(key, str) or not key.isascii() or not key for key in parameters):
        raise ToolError("API_PARAMETER_NAME", "API参数名必须是非空ASCII字符串。")
    if "client_secret" in parameters:
        raise ToolError("API_SECRET_IN_BODY", "client_secret仅用于本地签名，不能放入请求参数。")
    parts = [client_secret]
    for key in sorted(parameters):
        if key != "sign":
            parts.extend((key, scalar(parameters[key])))
    parts.append(client_secret)
    return hashlib.md5("".join(parts).encode("utf-8")).hexdigest().upper()


@dataclass(frozen=True)
class Credentials:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    access_token: str = field(repr=False)

    @classmethod
    def from_environment(cls):
        keys = ("PDD_CLIENT_ID", "PDD_CLIENT_SECRET", "PDD_ACCESS_TOKEN")
        values = [os.environ.get(key, "").strip() for key in keys]
        if not all(values):
            missing = [key for key, value in zip(keys, values) if not value]
            raise ToolError("API_CREDENTIALS_MISSING", "缺少本机环境配置：" + ", ".join(missing))
        return cls(*values)


def build_signed_request(method, business, credentials, timestamp=None):
    if not re.fullmatch(r"pdd\.[a-z0-9_.]+", method):
        raise ToolError("API_METHOD", "API接口名格式错误。")
    if any(key in PUBLIC_KEYS for key in business):
        raise ToolError("API_PUBLIC_OVERRIDE", "业务参数不能覆盖接口名、签名或其他公共参数。")
    payload = {key: scalar(value) for key, value in business.items()}
    payload.update({"type": method, "client_id": credentials.client_id, "data_type": "JSON",
                    "timestamp": str(int(time.time()) if timestamp is None else timestamp),
                    "access_token": credentials.access_token})
    if not re.fullmatch(r"[0-9]+", payload["timestamp"]):
        raise ToolError("API_TIMESTAMP", "时间戳必须是UNIX秒整数。")
    payload["sign"] = sign_parameters(payload, credentials.client_secret)
    return payload


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise ToolError("API_REDIRECT_BLOCKED", "官方网关发生重定向，停止请求以免转发授权令牌。")


class OfficialClient:
    """Read-only transport. No CLI live call is enabled until business schemas are mapped."""
    def __init__(self, credentials, store=None, timeout=20, attempts=3):
        if type(attempts) is not int or not 1 <= attempts <= 3:
            raise ToolError("API_RETRY_LIMIT", "API只读重试次数只能为1到3次。")
        self.credentials = credentials
        self.store = store
        self.timeout = timeout
        self.attempts = attempts
        self.opener = urllib.request.build_opener(NoRedirect())

    def event(self, method, code, **details):
        if self.store:
            self.store.event("official-api", code, method=method, **details)

    def call_read(self, method, business):
        if method not in READ_METHODS:
            raise ToolError("API_METHOD_NOT_ALLOWED", "当前调用基础仅允许已确认名称的只读接口；草稿写入和发布均未开放。")
        for attempt in range(1, self.attempts + 1):
            payload = build_signed_request(method, business, self.credentials)
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            request = urllib.request.Request(GATEWAY, data=body, method="POST",
                                             headers={"Content-Type": "application/json; charset=utf-8"})
            retryable = False
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    data = response.read(5 * 1024 * 1024 + 1)
                if len(data) > 5 * 1024 * 1024:
                    raise ToolError("API_RESPONSE_TOO_LARGE", "API响应超出5MiB限制。")
                try:
                    result = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise ToolError("API_RESPONSE_INVALID", "网关未返回有效UTF-8 JSON，未把响应当成商品数据。") from None
                if not isinstance(result, dict) or not result:
                    raise ToolError("API_RESPONSE_INVALID", "API响应必须是非空JSON对象。")
                if "error_response" not in result:
                    if not any(key.endswith("_response") for key in result):
                        raise ToolError("API_RESPONSE_INVALID", "响应没有官方API结果结构，未当成成功结果。")
                    self.event(method, "READ_RESPONSE", attempt=attempt)
                    return result
                error = result["error_response"]
                code = str(error.get("error_code", "")) if isinstance(error, dict) else ""
                code = code if re.fullmatch(r"[0-9]{1,10}", code) else "unknown"
                self.event(method, "API_ERROR", error_code=code, attempt=attempt)
                # Do not echo gateway error messages: they can contain request values or tokens.
                if code in {"20031", "30000", "20005"}:
                    raise ToolError("API_PERMISSION_DENIED", f"网关返回权限限制错误 {code}；已记录，停止重试。")
                if code in {"10019", "20032"}:
                    raise ToolError("API_AUTHORIZATION_INVALID", f"网关返回授权错误 {code}；需在本机检查应用授权。")
                if code in {"52102", "52103", "50000", "50002", "52001", "52002"}:
                    retryable = True
                else:
                    raise ToolError("API_CALL_REJECTED", f"网关返回错误 {code}，停止自动重试。")
            except urllib.error.HTTPError as exc:
                status = exc.code
                exc.close()
                self.event(method, "HTTP_ERROR", status=status, attempt=attempt)
                if status not in {500, 502, 503, 504}:
                    raise ToolError("API_HTTP_ERROR", f"网关返回HTTP {status}，停止自动重试。") from None
                retryable = True
            except (urllib.error.URLError, TimeoutError):
                self.event(method, "TRANSPORT_ERROR", attempt=attempt)
                retryable = True
            if retryable and attempt < self.attempts:
                self.event(method, "READ_RETRY", attempt=attempt)
                time.sleep(min(2 ** attempt, 4))
        raise ToolError("API_READ_FAILED", "官方API只读请求重试后仍失败；未产生草稿写入。")


def signature_self_check():
    # Public illustrative inputs from the user's official API guide, not real credentials.
    parameters = {"access_token": "asd78172s8ds9a921j9qqwda12312w1w21211", "client_id": 1,
                  "data_type": "XML", "type": "pdd.order.number.list.get", "timestamp": "1480411125",
                  "order_status": "1", "page": "1", "page_size": "10"}
    expected = "E4DE3ED21002510DED352819E7AE6775"
    actual = sign_parameters(parameters, "testSecret")
    return {"verified": actual == expected, "test": "official_guide_public_signature_example",
            "expected": expected, "actual": actual, "network_request_performed": False}
