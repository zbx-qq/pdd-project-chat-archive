"""Default: inspect the existing form only. No save unless --save-draft is explicit."""
from __future__ import annotations

import argparse
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError

from merchant_step1 import Tee
from pdd_tool.browser_attach import connected_browser
from pdd_tool.core import Store, ToolError, now, write_json
from pdd_tool.merchant_attribute_step import find_filled_form
from pdd_tool.merchant_draft_flow import preflight, save_current_draft
from pdd_tool.merchant_fill import prepare_product


def main(argv=None):
    parser = argparse.ArgumentParser(description='默认只检查已填写的商品；不保存、不上架。')
    parser.add_argument('--cdp-url', default='chrome')
    parser.add_argument('--goods-id', default='998202043947')
    parser.add_argument('--store-name', default='曼哈顿3C数码')
    parser.add_argument('--data', type=Path, default=Path(__file__).resolve().parent / 'data')
    parser.add_argument('--save-draft', action='store_true', help='明确选择保存模式：检查通过后保存一次，再重新打开核验；绝不上架。')
    args = parser.parse_args(argv)
    result_path = args.data / 'merchant-draft' / 'result.json'
    try:
        prepared = prepare_product(args.data, args.goods_id, args.store_name)
        mode = '保存并重新打开核验' if args.save_draft else '只检查当前填写内容，不保存、不上架'
        print(f'本轮：{mode}。目标店铺：{args.store_name}，来源商品：{args.goods_id}。', flush=True)
        with closing(Store(args.data)) as store, connected_browser(args.cdp_url) as browser:
            page = find_filled_form(browser, prepared)
            page.bring_to_front()
            if args.save_draft:
                report = save_current_draft(page, prepared, store,
                                            progress=lambda report: write_json(result_path, report))
            else:
                report = preflight(page, prepared, store)
        write_json(result_path, report)
        if not args.save_draft:
            if report['problems']:
                for problem in report['problems']:
                    print(f'待处理：{problem["message"]}', flush=True)
                print('检查未通过；没有点击保存，也没有创建草稿尝试记录。', flush=True)
                return 1
            print('保存前检查通过。本轮只检查，尚未保存草稿。', flush=True)
        else:
            print('草稿已重新打开并核对通过。' if report['verified'] else '草稿已保存，但回读存在差异；见结果文件。', flush=True)
        print(f'结果：{result_path}', flush=True)
        return 0 if not args.save_draft or report['verified'] else 1
    except (ToolError, PlaywrightError, OSError, ValueError) as error:
        # If a click may have occurred, keep the durable per-attempt report;
        # never overwrite it with a false draft_saved=False assertion.
        failure = {'code': getattr(error, 'code', type(error).__name__), 'message': str(error),
                   'save_mode_requested': args.save_draft, 'checked_at': now()}
        write_json(args.data / 'merchant-draft' / 'last-error.json', failure)
        if not args.save_draft:
            write_json(result_path, {**failure, 'status': 'draft_precheck_failed',
                                     'draft_saved': False, 'publish_clicked': False})
        print(f'流程停止：{error}', flush=True)
        print(f'记录：{args.data / "merchant-draft"}；不会自动再次保存。', flush=True)
        return 1


def logged_main():
    log_path = Path(__file__).resolve().parent / 'data' / 'merchant-draft' / 'run.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open('a', encoding='utf-8', buffering=1) as log:
        with redirect_stdout(Tee(sys.stdout, log)), redirect_stderr(Tee(sys.stderr, log)):
            print(f'开始运行：{now()}；日志：{log_path}', flush=True)
            return main()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    raise SystemExit(logged_main())
