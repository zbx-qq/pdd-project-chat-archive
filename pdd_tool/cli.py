from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .core import (PRODUCT_FIELDS, Store, ToolError, digest, dumps, edit_product,
                   read_json, write_json)


TEST_LINKS = [
    ("own", "https://mobile.yangkeduo.com/goods.html?goods_id=1016129802918"),
    ("own", "https://mobile.yangkeduo.com/goods.html?goods_id=1016129679474"),
    ("own", "https://mobile.yangkeduo.com/goods.html?goods_id=1016129634744"),
    ("external", "https://mobile.yangkeduo.com/goods1.html?ps=x7ZfKfiVkP"),
    ("external", "https://mobile.yangkeduo.com/goods2.html?ps=QygZV5Hbj9"),
    ("external", "https://mobile.yangkeduo.com/goods1.html?ps=bmQhFakPEj"),
]


def output(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def profile(args):
    if not Path(args.config).is_file():
        raise ToolError("CONFIG_REQUIRED", "复制config.example.json为config.local.json，并按实际页面配置。")
    return read_json(args.config)


def api_status(store):
    keys = ("PDD_CLIENT_ID", "PDD_CLIENT_SECRET", "PDD_ACCESS_TOKEN")
    missing = [key for key in keys if not os.environ.get(key)]
    from .official import GATEWAY, signature_self_check
    operations = {
        "product_read": ("catalog_only", ["pdd.goods.information.get", "pdd.goods.detail.get"]),
        "shipping_read": ("guide_and_catalog_only", ["pdd.goods.logistics.template.get"]),
        "category_read": ("guide_and_catalog_only", ["pdd.goods.authorization.cats", "pdd.goods.cat.rule.get"]),
        "draft_save": ("detailed_document_supplied", ["pdd.goods.edit.goods.commit"]),
        "draft_reopen": ("commit_detail_document_supplied_list_catalog_only", ["pdd.goods.commit.detail.get", "pdd.goods.commit.list.get"]),
    }
    result = {"status": "credentials_missing" if missing else "business_mapping_and_live_permission_test_required",
              "missing_environment_variable_names": missing,
              "official_documentation": "https://open.pinduoduo.com/",
              "documentation_source": "用户提供的官方页面正文；未通过工具直接访问受限站点",
              "gateway": GATEWAY,
              "permission_test_performed": False,
              "api_transport_implemented": True,
              "draft_read_api_implemented": True,
              "draft_read_normalizer_implemented": True,
              "signature_example_check": signature_self_check(),
              "read_api_implemented": False, "write_api_implemented": False,
              "strategy": "official_api_first_per_operation_then_browser",
              "operation_assessment": {
                  operation: {"documentation_status": status, "methods": methods,
                              "live_permission_status": "not_tested", "workflow_implemented": False,
                              "preferred": "official_api",
                              "fallback": "browser_after_recording_api_limitation"}
                  for operation, (status, methods) in operations.items()
              },
              "browser_write_scope": "draft_box_only_with_confirmation_before_first_save",
              "reason": "已收到官方调用、授权、发布及草稿新增/提交/详情文档；签名与草稿详情字段映射已本地实现。尚未接通商品采集、应用授权、草稿创建和完整回读流程，未执行真实请求或测试权限。",
              "note": "缺少应用凭据不等同于平台拒绝权限；商家网页登录也不等同于开放平台OAuth授权。"}
    write_json(store.root / "api-diagnostic.json", result)
    store.event("api-check", result["status"], missing_names=missing)
    return result


def report(store):
    links = [dict(row) for row in store.db.execute("SELECT * FROM links ORDER BY id")]
    products = []
    for row in store.db.execute("SELECT goods_id,source_json,edited_json,captured_at,evidence_path FROM products"):
        product = json.loads(row["source_json"])
        products.append({"goods_id": row["goods_id"], "missing": product.get("missing"),
                         "has_edit": bool(row["edited_json"]), "captured_at": row["captured_at"],
                         "evidence_path": row["evidence_path"]})
    drafts = []
    for row in store.db.execute("SELECT * FROM drafts"):
        record = {key: row[key] for key in ("id", "store_id", "goods_id", "state", "remote_id", "error", "updated_at")}
        record["change_summary"] = json.loads(row["payload_json"]).get("change_summary", {})
        drafts.append(record)
    result = {"links": links, "products": products, "drafts": drafts,
              "external_e2e_passed": any(row["state"] == "verified" and all(row["change_summary"].get(k) for k in ("title", "specs", "prices", "stocks")) and any(
                  link["goods_id"] == row["goods_id"] and link["source"] == "external" for link in links) for row in drafts),
              "uncollected_product_fields": list(PRODUCT_FIELDS) if not products else None}
    write_json(store.root / "status.json", result)
    return result


def parser():
    root = argparse.ArgumentParser(description="拼多多商品采集与草稿工具（本地SQLite，不正式发布）")
    root.add_argument("--data", default="data", help="本地数据目录，默认data")
    root.add_argument("--config", default="config.local.json", help="已验证页面映射配置")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化SQLite并登记用户提供的六条链接")
    p = commands.add_parser("add-link", help="登记链接及来源")
    p.add_argument("url")
    p.add_argument("--source", choices=("own", "external"), required=True)
    commands.add_parser("api-check", help="检查官方API前置条件，不输出密钥")
    commands.add_parser("api-self-test", help="使用官方公开示例校验MD5签名，不访问网络")
    p = commands.add_parser("inspect-html", help="自动识别已提供的商家页面HTML，保存字段和SKU缺失报告；不访问网站、不改商品")
    p.add_argument("html_file", help="页面HTML或粘贴文本文件")
    p = commands.add_parser("http-probe", help="单次只读测试公共商品HTTP入口，不访问商家后台、不保存草稿")
    p.add_argument("link_id", type=int)
    p = commands.add_parser("api-read-draft", help="只读查询本人已授权店铺的已知草稿；保存原始响应与字段映射")
    p.add_argument("goods_id", help="目标草稿的远端商品ID")
    p.add_argument("goods_commit_id", help="目标草稿ID")
    p.add_argument("--expected", help="可选：已审阅的新增草稿业务参数JSON文件，逐字段比较；仅支持已实现字段")
    p = commands.add_parser("login", help="打开独立浏览器，由用户手动登录，按回车退出")
    p.add_argument("--merchant", action="store_true")
    p = commands.add_parser("collect", help="只读采集一条真实商品；遇登录/验证即停止")
    p.add_argument("link_id", type=int)
    p = commands.add_parser("collect-url", help="用项目Python浏览器读取商品；首次由本人登录，不需要API密钥或复制Cookie")
    p.add_argument("url")
    p.add_argument("--source", choices=("own", "external"), required=True)
    p.add_argument("--browser", choices=("chrome", "msedge", "chromium"), default="chrome")
    p.add_argument("--login-wait", type=int, default=300)
    p.add_argument("--executable-path", help="本机已安装浏览器exe的绝对路径")
    p = commands.add_parser("show")
    p.add_argument("goods_id")
    p.add_argument("--edited", action="store_true")
    p = commands.add_parser("authorize", help="明确记录商品和图片的授权依据")
    p.add_argument("goods_id")
    p.add_argument("--store", required=True)
    p.add_argument("--note", required=True)
    p.add_argument("--by", required=True)
    p = commands.add_parser("download", help="只下载已经确认授权的图片")
    p.add_argument("goods_id")
    p = commands.add_parser("edit", help="按规则生成修改副本，保留原始数据")
    p.add_argument("goods_id")
    p.add_argument("--template", default="{original}")
    p.add_argument("--limit", type=int, choices=(30, 60), required=True)
    p.add_argument("--values", help="模板变量JSON文件，只接受已有真实文案/人工填写")
    p.add_argument("--model", action="append", default=[])
    p.add_argument("--dimension", default="型号")
    p.add_argument("--price", help="统一价格，单位元")
    p.add_argument("--stock", type=int)
    p.add_argument("--rename", help="规格值字面量重命名字典JSON文件")
    p.add_argument("--new-image", help="新增型号图片URL，必须有授权且与型号相符")
    commands.add_parser("merchant-options", help="读取真实目标店铺运费模板及类目属性")
    for name in ("plan", "save-draft"):
        p = commands.add_parser(name, help="展示拟提交内容" if name == "plan" else "人工确认后仅保存草稿并重新打开核验")
        p.add_argument("goods_id")
        p.add_argument("--shipping", required=True, help="实际运费模板ID")
        p.add_argument("--dispatch", required=True, help="实际发货设置值")
    p = commands.add_parser("verify-draft", help="重新打开已有草稿，永不重新创建")
    p.add_argument("draft_id", type=int)
    commands.add_parser("status", help="输出真实进展及是否通过外部商品全流程验收")
    return root


def run(args, store):
    command = args.command
    if command == "init":
        return [store.add_link(url, source) for source, url in TEST_LINKS]
    if command == "add-link":
        return store.add_link(args.url, args.source)
    if command == "api-check":
        return api_status(store)
    if command == "api-self-test":
        from .official import signature_self_check
        result = signature_self_check()
        store.event("api-self-test", "PASSED" if result["verified"] else "FAILED")
        return result
    if command == "inspect-html":
        from .merchant_dom import inspect_file
        result = inspect_file(args.html_file, store.root)
        store.event("inspect-html", "OFFLINE_SAMPLE_INSPECTED", goods_id=result["goods_id"],
                    sku_coverage=result["sku_coverage"])
        return result
    if command == "http-probe":
        from .http_probe import probe_public_product
        return probe_public_product(store, args.link_id)
    if command == "api-read-draft":
        from .official import Credentials, OfficialClient
        from .official_drafts import compare_draft_request, read_commit_detail
        credentials = Credentials.from_environment()
        actual, evidence_path = read_commit_detail(OfficialClient(credentials, store), args.goods_id, args.goods_commit_id)
        result = {"actual": actual, "evidence_path": evidence_path,
                  "note": "只读已有草稿，不证明来源商品采集或草稿创建流程已通过；本命令不更新全流程验收状态。"}
        if args.expected:
            verification = compare_draft_request(read_json(args.expected), actual)
            result.update(verification)
            write_json(Path(evidence_path) / "verification.json", verification)
        return result
    if command == "status":
        return report(store)
    if command == "show":
        return store.product(args.goods_id, args.edited)
    if command == "collect-url":
        from .product_session import collect_url
        return collect_url(store, args.url, args.source, args.browser, args.login_wait,
                           executable_path=args.executable_path)
    if command == "authorize":
        store.authorize(args.goods_id, args.store, args.note, args.by)
        return {"status": "user_attested", "goods_id": args.goods_id}
    if command == "edit":
        edited = edit_product(store.product(args.goods_id), template=args.template, limit=args.limit,
                              values=read_json(args.values) if args.values else {}, models=args.model,
                              model_dimension=args.dimension, price=args.price, stock=args.stock,
                              rename=read_json(args.rename) if args.rename else {}, new_image=args.new_image)
        store.db.execute("UPDATE products SET edited_json=? WHERE goods_id=?", (dumps(edited), args.goods_id))
        store.db.commit()
        write_json(store.root / "edits" / f"{args.goods_id}.json", edited)
        store.event("edit", "SAVED_LOCAL", goods_id=args.goods_id, payload_hash=digest(edited))
        return edited
    config = profile(args)
    if command == "download":
        from .assets import download_assets
        return download_assets(store, args.goods_id, config.get("image_hosts", []))
    from . import browser
    if command == "login":
        if not sys.stdin.isatty():
            raise ToolError("INTERACTIVE_REQUIRED", "登录必须在本机交互终端运行，由你亲自操作。")
        with browser.session(store, config) as context:
            page = context.new_page()
            page.goto("https://mms.pinduoduo.com/" if args.merchant else "https://mobile.yangkeduo.com/", wait_until="domcontentloaded")
            input("请在打开的浏览器中自行完成登录/验证码。完成后回到这里按回车保存本地会话。")
        return {"status": "user_finished_browser_session", "note": "不代表已核实登录或店铺身份。"}
    if command == "collect":
        if not (store.root / "api-diagnostic.json").exists():
            api_status(store)
        store.event("collect", "BROWSER_FALLBACK", reason="官方接口未接通；只读浏览器尝试，不代表API权限被拒。")
        return browser.collect(store, config, args.link_id)
    if command == "merchant-options":
        return browser.inspect_merchant(store, config)
    from . import drafts
    if command == "verify-draft":
        return drafts.verify_saved(store, config, args.draft_id)
    if command in ("plan", "save-draft"):
        payload = drafts.plan(store, config, args.goods_id, args.shipping, args.dispatch)
        if command == "plan":
            return payload
        if not sys.stdin.isatty():
            raise ToolError("INTERACTIVE_REQUIRED", "首次保存必须在交互终端审阅；不接受管道确认或--yes跳过。")
        output(payload)
        token = "保存草稿 " + digest(payload)[:12]
        print("以上为将提交到指定店铺的完整内容；只保存草稿。")
        response = input(f"确认后请输入：{token}\n> ")
        return drafts.save_draft(store, config, payload, response)
    raise ToolError("UNKNOWN_COMMAND", command)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    store = Store(args.data)
    try:
        result = run(args, store)
        output(result)
        if isinstance(result, dict) and result.get("verified") is False:
            return 2
        return 0
    except (ToolError, ValueError, KeyError, OSError) as exc:
        code = exc.code if isinstance(exc, ToolError) else type(exc).__name__
        # Exception messages from network/browser libraries may contain credentials. Do not log them.
        store.event(args.command, code)
        output({"ok": False, "code": code, "message": str(exc) if isinstance(exc, ToolError) else "配置或文件错误，请检查输入。"})
        return 2
    except KeyboardInterrupt:
        store.event(args.command, "USER_INTERRUPTED")
        return 130
    except Exception as exc:
        store.event(args.command, "UNEXPECTED_ERROR", exception_type=type(exc).__name__)
        output({"ok": False, "code": "UNEXPECTED_ERROR", "exception_type": type(exc).__name__,
                "message": "流程停止，已完成数据保留。不要直接重试草稿写入，先检查状态。"})
        return 2
    finally:
        store.close()
