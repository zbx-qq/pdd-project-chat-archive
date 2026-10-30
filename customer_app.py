"""Entry point of the distributable Windows customer application."""
import sys

from pdd_tool.web_server import main


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    print('商品工作台：首次使用请在“授权使用”中激活。运行期间请保留此窗口。', flush=True)
    raise SystemExit(main())
