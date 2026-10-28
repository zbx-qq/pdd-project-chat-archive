"""本地交互入口；使用项目Python实现，不依赖聊天中的浏览器桥接器。"""
from pathlib import Path
import sys

from pdd_tool.cli import main


if __name__ == "__main__":
    project = Path(__file__).resolve().parent
    print("拼多多商品采集：请使用获授权的商品；只读采集，不发布。")
    print("不需要API密钥，不需要复制Cookie。首次请在程序打开的浏览器中自行登录。")
    url = input("商品链接：").strip()
    source = input("来源：本店填own，其他店铺填external：").strip()
    code = main(["--data", str(project / "data"), "collect-url", url, "--source", source])
    print("结果及缺失字段已输出；采集证据保存在项目data目录。")
    sys.exit(code)
