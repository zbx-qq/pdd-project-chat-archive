"""Standalone seller entry point; its signing key stays outside the EXE."""
import sys

from pdd_tool.web_server import main


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        raise SystemExit(main(seller=True))
    except Exception as error:
        print(f'管理端启动失败：{error}', flush=True)
        raise SystemExit(1)
