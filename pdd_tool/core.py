from __future__ import annotations

import copy
import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from string import Formatter
from urllib.parse import parse_qs, urlencode, urlparse


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(obj):
    return hashlib.sha256(dumps(obj).encode()).hexdigest()


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def validate_url(url, hosts=("mobile.yangkeduo.com",)):
    parsed = urlparse(url)
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username
            or parsed.password or parsed.port not in (None, 443)):
        raise ToolError("UNSAFE_URL", "只接受指定平台 HTTPS 地址，禁止自定义主机或凭据。")
    return parsed


def parse_link(url):
    parsed = validate_url(url)
    if parsed.path not in ("/goods.html", "/goods1.html", "/goods2.html"):
        raise ToolError("INVALID_LINK", "仅支持 goods.html / goods1.html / goods2.html 商品链接。")
    query = parse_qs(parsed.query)
    for name in ("goods_id", "ps"):
        if len(query.get(name, [])) > 1:
            raise ToolError("AMBIGUOUS_LINK", f"重复参数：{name}")
    goods_id = query.get("goods_id", [None])[0]
    ps = query.get("ps", [None])[0]
    if goods_id is not None and not re.fullmatch(r"[1-9][0-9]{0,24}", goods_id):
        raise ToolError("INVALID_GOODS_ID", "商品ID格式错误。")
    if ps is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ps):
        raise ToolError("INVALID_SHARE", "分享码格式错误。")
    if not goods_id and not ps:
        raise ToolError("MISSING_ID", "链接缺少 goods_id 或 ps。")
    return {"original_url": url, "goods_id": goods_id, "share_code": ps,
            "canonical_url": canonical(goods_id) if goods_id else None}


def canonical(goods_id):
    return "https://mobile.yangkeduo.com/goods.html?" + urlencode({"goods_id": goods_id})


def id_from_navigation(url):
    """Read public URL/encoded login return URL only; never decode private tokens."""
    for _ in range(4):
        parsed = validate_url(url)
        query = parse_qs(parsed.query)
        goods_id = query.get("goods_id", [None])[0]
        if goods_id:
            return parse_link(canonical(goods_id))["goods_id"]
        nested = query.get("from", [None])[0]
        if not nested:
            break
        url = nested
    return None


PRODUCT_FIELDS = ("title", "main_images", "detail_images", "sku_images", "skus", "category_id", "attributes")


def missing_fields(product):
    missing = [key for key in PRODUCT_FIELDS if product.get(key) in (None, [], {}, "")]
    for index, sku in enumerate(product.get("skus") or []):
        for key in ("specs", "price_cents", "stock", "image_url"):
            if sku.get(key) in (None, "", [], {}):
                missing.append(f"skus[{index}].{key}")
        if isinstance(sku.get("specs"), dict) and any(v in (None, "") for v in sku["specs"].values()):
            missing.append(f"skus[{index}].specs.values")
        if "single_price_cents" in sku and sku["single_price_cents"] is None:
            missing.append(f"skus[{index}].single_price_cents")
    for index, attribute in enumerate(product.get("attributes") or []):
        if not attribute.get("name") or attribute.get("value") in (None, ""):
            missing.append(f"attributes[{index}]")
    return missing


def cents(value):
    try:
        number = Decimal(str(value))
        result = number * 100
        if not number.is_finite() or number <= 0 or result != result.to_integral_value():
            raise ValueError()
        return int(result)
    except (InvalidOperation, ValueError, OverflowError):
        raise ToolError("INVALID_PRICE", "价格必须为正数，且最多两位小数。") from None


def norm(value):
    return unicodedata.normalize("NFKC", str(value)).strip().casefold()


def title_from_template(template, values, limit):
    if limit not in (30, 60):
        raise ToolError("TITLE_LIMIT", "标题上限只能选择30或60个Unicode字符。")
    for _, field, spec, conversion in Formatter().parse(template):
        if field is not None and (field not in values or not re.fullmatch(r"[a-z_]+", field)
                                  or spec or conversion):
            raise ToolError("TITLE_TEMPLATE", f"模板变量不可用：{field}")
    title = re.sub(r"\s+", " ", template.format_map(values)).strip()
    if not title:
        raise ToolError("EMPTY_TITLE", "标题不能为空。")
    return {"title": title[:limit], "full_title": title, "limit": limit,
            "truncated": len(title) > limit, "count": len(title[:limit]),
            "utf8_bytes": len(title[:limit].encode("utf-8"))}


def edit_product(original, *, template, limit, values, models, model_dimension,
                 price=None, stock=None, rename=None, new_image=None):
    if not original.get("title") or not original.get("skus"):
        raise ToolError("MISSING_SOURCE", "真实标题及原始SKU未取得，不能生成修改稿。")
    edited = copy.deepcopy(original)
    result = title_from_template(template, {**values, "original": original["title"]}, limit)
    edited["title"] = result["title"]
    edited["title_rule"] = result
    rename = rename or {}
    rows = edited["skus"]
    for row in rows:
        if not isinstance(row.get("specs"), dict) or not row["specs"]:
            raise ToolError("MISSING_SPECS", "原SKU规格缺失，不能猜测。")
    models = list(dict.fromkeys(m.strip() for m in models if m.strip()))
    if models:
        if any(model_dimension not in row["specs"] for row in rows):
            raise ToolError("MODEL_DIMENSION", "选定的型号规格维度不存在；请按实际规格指定。")
        # Preserve other dimensions; generate one row per existing combination and new model.
        variants = {}
        for row in rows:
            key = tuple(sorted((k, norm(v)) for k, v in row["specs"].items() if k != model_dimension))
            variants.setdefault(key, row)
        known = {tuple(sorted((k, norm(v)) for k, v in row["specs"].items())) for row in rows}
        for source in variants.values():
            for model in models:
                new = copy.deepcopy(source)
                new["specs"][model_dimension] = model
                key = tuple(sorted((k, norm(v)) for k, v in new["specs"].items()))
                if key in known:
                    continue
                known.add(key)
                new.update({"source_sku_id": source.get("source_sku_id"), "sku_id": None,
                            "is_new": True, "image_url": new_image,
                            "price_cents": None, "stock": None})
                for price_key in ("group_price_cents", "single_price_cents"):
                    if price_key in new:
                        new[price_key] = None
                rows.append(new)
    seen = set()
    for row in rows:
        # Rename is explicit literal replacement of spec values, not a merge of source SKUs.
        row["specs"] = {k: rename.get(str(v), str(v)) for k, v in row["specs"].items()}
        key = tuple(sorted((k, norm(v)) for k, v in row["specs"].items()))
        if key in seen:
            raise ToolError("SKU_COLLISION", "统一命名会合并不同原SKU，请修改规则；没有静默删除原SKU。")
        seen.add(key)
        row["name"] = " / ".join(row["specs"].values())
        if price is not None:
            row["price_cents"] = cents(price)
            if "group_price_cents" in row:
                row["group_price_cents"] = row["price_cents"]
        if stock is not None:
            if type(stock) is not int or stock < 0:
                raise ToolError("INVALID_STOCK", "库存必须是非负整数。")
            row["stock"] = stock
    edited["sku_images"] = list(dict.fromkeys(r["image_url"] for r in rows if r.get("image_url")))
    edited["missing"] = missing_fields(edited)
    return edited


class Store:
    def __init__(self, root="data"):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "products.sqlite3", timeout=20)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS links (
          id INTEGER PRIMARY KEY, original_url TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
          goods_id TEXT, share_code TEXT, canonical_url TEXT, status TEXT NOT NULL,
          reason TEXT, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS products (
          goods_id TEXT PRIMARY KEY, source_json TEXT NOT NULL, edited_json TEXT,
          evidence_path TEXT NOT NULL, source_hash TEXT NOT NULL, captured_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rights (
          goods_id TEXT PRIMARY KEY, store_name TEXT NOT NULL, note TEXT NOT NULL,
          confirmed_by TEXT NOT NULL, confirmed_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS assets (
          goods_id TEXT NOT NULL, url TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
          PRIMARY KEY(goods_id,url));
        CREATE TABLE IF NOT EXISTS drafts (
          id INTEGER PRIMARY KEY, store_id TEXT NOT NULL, goods_id TEXT NOT NULL,
          payload_hash TEXT NOT NULL, payload_json TEXT NOT NULL, state TEXT NOT NULL,
          remote_id TEXT, remote_url TEXT, error TEXT, updated_at TEXT NOT NULL,
          UNIQUE(store_id,goods_id));
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY, time TEXT NOT NULL, action TEXT NOT NULL,
          code TEXT NOT NULL, detail_json TEXT NOT NULL);
        ''')
        self.db.commit()

    def close(self):
        self.db.close()

    def event(self, action, code, **details):
        # Callers must pass sanitized context, never cookies, raw URLs or credentials.
        record = {"time": now(), "action": action, "code": code, **details}
        self.db.execute("INSERT INTO events(time,action,code,detail_json) VALUES(?,?,?,?)",
                        (record["time"], action, code, dumps(details)))
        self.db.commit()
        with (self.root / "run.jsonl").open("a", encoding="utf-8") as log:
            log.write(dumps(record) + "\n")

    def add_link(self, url, source):
        if source not in ("own", "external"):
            raise ToolError("INVALID_SOURCE", "来源只能为 own / external。")
        parsed = parse_link(url)
        with self.db:
            existing = self.db.execute("SELECT source FROM links WHERE original_url=?", (url,)).fetchone()
            if existing and existing["source"] != source:
                raise ToolError("SOURCE_CONFLICT", "同一链接来源冲突。")
            self.db.execute('''INSERT OR IGNORE INTO links
              (original_url,source,goods_id,share_code,canonical_url,status,updated_at)
              VALUES(?,?,?,?,?,?,?)''', (url, source, parsed["goods_id"], parsed["share_code"],
                                         parsed["canonical_url"], "parsed" if parsed["goods_id"] else "unresolved", now()))
        return dict(self.db.execute("SELECT * FROM links WHERE original_url=?", (url,)).fetchone())

    def resolve(self, link_id, goods_id, status, reason):
        row = self.db.execute("SELECT * FROM links WHERE id=?", (link_id,)).fetchone()
        if not row:
            raise ToolError("LINK_NOT_FOUND", "链接记录不存在。")
        if goods_id:
            parse_link(canonical(goods_id))
            if row["goods_id"] and row["goods_id"] != goods_id:
                raise ToolError("ID_CONFLICT", "原商品ID与跳转商品ID不一致。")
        self.db.execute('''UPDATE links SET goods_id=COALESCE(?,goods_id),
          canonical_url=COALESCE(?,canonical_url),status=?,reason=?,updated_at=? WHERE id=?''',
                        (goods_id, canonical(goods_id) if goods_id else None, status, reason, now(), link_id))
        self.db.commit()

    def save_product(self, product, evidence):
        goods_id = product.get("goods_id")
        parse_link(canonical(goods_id))
        product = copy.deepcopy(product)
        product["missing"] = missing_fields(product)
        source_hash = digest(product)
        previous = self.db.execute("SELECT source_hash FROM products WHERE goods_id=?", (goods_id,)).fetchone()
        with self.db:
            self.db.execute('''INSERT INTO products VALUES(?,?,NULL,?,?,?)
              ON CONFLICT(goods_id) DO UPDATE SET source_json=excluded.source_json,
              evidence_path=excluded.evidence_path,source_hash=excluded.source_hash,captured_at=excluded.captured_at,
              edited_json=CASE WHEN products.source_hash=excluded.source_hash THEN products.edited_json ELSE NULL END''',
                            (goods_id, dumps(product), str(evidence), source_hash, now()))
        if previous and previous["source_hash"] != source_hash:
            self.event("capture", "SOURCE_CHANGED", goods_id=goods_id, edits_invalidated=True)

    def product(self, goods_id, edited=False):
        row = self.db.execute("SELECT * FROM products WHERE goods_id=?", (goods_id,)).fetchone()
        if not row:
            raise ToolError("PRODUCT_NOT_FOUND", "尚无真实商品数据。先采集，不能用示例冒充。")
        if edited and not row["edited_json"]:
            raise ToolError("NO_EDIT", "尚未生成修改稿。")
        return json.loads(row["edited_json"] if edited else row["source_json"])

    def authorize(self, goods_id, store_name, note, confirmed_by):
        if not all(str(v).strip() for v in (store_name, note, confirmed_by)):
            raise ToolError("RIGHTS_REQUIRED", "必须填写授权店铺、授权依据和确认人。")
        self.db.execute("INSERT OR REPLACE INTO rights VALUES(?,?,?,?,?)",
                        (goods_id, store_name, note, confirmed_by, now()))
        self.db.commit()
        self.event("rights", "USER_ATTESTED", goods_id=goods_id, store_name=store_name)

    def require_rights(self, goods_id):
        row = self.db.execute("SELECT * FROM rights WHERE goods_id=?", (goods_id,)).fetchone()
        if not row:
            raise ToolError("RIGHTS_UNCONFIRMED", "商品及素材授权未确认，禁止下载、复用或提交。")
        return dict(row)

    def reserve_draft(self, payload):
        # Durable lock before any remote click. Unknown outcomes are never auto-retried.
        try:
            with self.db:
                cursor = self.db.execute('''INSERT INTO drafts
                  (store_id,goods_id,payload_hash,payload_json,state,updated_at) VALUES(?,?,?,?,?,?)''',
                                         (payload["store_id"], payload["goods_id"], digest(payload),
                                          dumps(payload), "reserved", now()))
        except sqlite3.IntegrityError:
            raise ToolError("DUPLICATE_DRAFT", "该店铺/来源商品已有草稿尝试；先重新读取核验，禁止重复创建。") from None
        return cursor.lastrowid

    def draft_state(self, draft_id, state, remote_id=None, remote_url=None, error=None):
        self.db.execute('''UPDATE drafts SET state=?,remote_id=COALESCE(?,remote_id),
          remote_url=COALESCE(?,remote_url),error=?,updated_at=? WHERE id=?''',
                        (state, remote_id, remote_url, error, now(), draft_id))
        self.db.commit()
