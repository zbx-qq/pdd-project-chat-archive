"""Assemble source and portable seller/customer executables with the same issuer."""
from pathlib import Path
import argparse
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def assemble(destination):
    destination = Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=False)
    admin, buyer, source = (destination / name for name in ('admin', 'buyer', 'source'))
    for directory in (admin, buyer, source):
        directory.mkdir()
    for name, directory in [('PddAdmin.exe', admin), ('PddWorkbench.exe', buyer)]:
        shutil.copy2(ROOT / 'release' / name, directory / name)
    key = ROOT / 'data' / 'license-issuer' / 'issuer-private.key'
    for directory in (admin, source):
        target = directory / 'data' / 'license-issuer' / key.name
        target.parent.mkdir(parents=True)
        shutil.copy2(key, target)
    database = ROOT / 'data' / 'products.sqlite3'
    if database.exists():
        with sqlite3.connect(f'{database.as_uri()}?mode=ro', uri=True) as original:
            with sqlite3.connect(admin / 'data' / 'products.sqlite3') as copy:
                original.backup(copy)
    for config in (ROOT / 'data' / 'config.local.json', ROOT / 'config.local.json'):
        if config.is_file():
            shutil.copy2(config, admin / 'data' / 'config.local.json')
    images = ROOT / 'data' / 'images'
    if images.is_dir():
        shutil.copytree(images, admin / 'data' / 'images')
    files = subprocess.check_output(['git', '-c', 'core.quotepath=false', 'ls-files', '-z', '--cached', '--others', '--exclude-standard'], cwd=ROOT).decode('utf-8').split('\0')
    for relative in filter(None, files):
        original = ROOT / relative
        if original.is_file():
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(original, target)
    # These launchers resolve relative to the delivery directory on any drive.
    launchers = {
        '启动管理端.bat': '@echo off\r\ncd /d "%~dp0"\r\n"admin\\PddAdmin.exe" %*\r\nif errorlevel 1 pause\r\n',
        '启动买家端.bat': '@echo off\r\ncd /d "%~dp0"\r\n"buyer\\PddWorkbench.exe" --data "%~dp0buyer\\data" %*\r\nif errorlevel 1 pause\r\n',
    }
    for name, content in launchers.items():
        (destination / name).write_bytes(content.encode('utf-8'))
    (source / '启动前台.bat').write_bytes(b'@echo off\r\ncd /d "%~dp0"\r\nif exist "..\\admin\\PddAdmin.exe" (\r\n "..\\admin\\PddAdmin.exe" %*\r\n) else (\r\n python start_web.py %*\r\n)\r\nif errorlevel 1 pause\r\n')
    (source / '打包Windows程序.bat').write_bytes(b'@echo off\r\ncd /d "%~dp0"\r\nif exist ".venv\\Scripts\\python.exe" (set "PDD_PY=.venv\\Scripts\\python.exe") else (set "PDD_PY=python")\r\n"%PDD_PY%" tools\\build_windows.py --admin\r\nif errorlevel 1 goto end\r\n"%PDD_PY%" tools\\build_windows.py\r\n:end\r\npause\r\n')
    instructions = '''拼多多完整交付包（Windows 64位）

解压整个文件夹到可写目录，双击“启动管理端.bat”。无需安装 Python、Conda 或项目依赖。
管理端默认 http://127.0.0.1:8877，可直接管理商品、生成授权码、下载买家程序。
使用采集和填写功能时，电脑须已安装 Chrome；在工作台点击“浏览器连接 → 一键打开专用Chrome”，首次在专用窗口自行登录。Chrome 141 可使用此独立资料目录连接方式，无需 Chrome 144 的设置开关。
保留程序控制台窗口；关闭该窗口或按 Ctrl+C 即停止对应服务。不要直接在 ZIP 内运行。

双击“启动买家端.bat”打开 http://127.0.0.1:8878，输入管理端生成的授权码并填写目标店铺。
两端可以同时运行。若端口占用，请关闭对应旧服务，或在命令行追加 --port 指定其他端口。
发给普通客户时只发 buyer 文件夹和授权码；不要把整套管理交付包发给普通客户。

admin/data 保存管理端数据和签名私钥；通过根目录启动买家端时，buyer/data 保存买家数据。
专用Chrome登录资料位于各自 data/chrome-profile，仅留本机；换电脑请重新登录，不要随包分发。
迁移时停止程序后复制程序与业务数据（跳过 chrome-profile）；请备份 admin/data，保留同一私钥，旧授权码才能继续使用。
本包沿用交付时的签名，包含本机现有商品数据库与必要配置，不包含浏览器登录凭据；换电脑需自行登录 Chrome。

source 是完整源码（含测试和构建脚本）。源码运行/修改/重新打包需要开发环境，已生成的 EXE 日常运行不需要。
重建时用 Python 3.11+ 创建虚拟环境，安装 source/requirements-delivery.txt，执行 source/打包Windows程序.bat。
source/data/license-issuer 中保留同一签名私钥，仅用于受托开发者重建，不能公开发布。
Chrome 与拼多多在线访问仍依赖网络；本包不表示真实店铺保存、上架流程已经验收。
'''
    (destination / '使用说明.txt').write_text(instructions, encoding='utf-8-sig')
    from importlib.metadata import version
    dependencies = ['playwright', 'greenlet', 'pyee', 'typing_extensions', 'cryptography', 'cffi', 'pycparser', 'pyinstaller', 'pyinstaller-hooks-contrib', 'setuptools', 'wheel']
    (source / 'requirements-delivery.txt').write_text(''.join(f'{name}=={version(name)}\n' for name in dependencies), encoding='utf-8')
    metadata = {name: json.loads((ROOT / 'release' / filename).read_text()) for name, filename in [('admin', 'build-info-admin.json'), ('buyer', 'build-info.json')]}
    assert metadata['admin']['issuer'] == metadata['buyer']['issuer']
    metadata['files'] = {p.relative_to(destination).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(destination.rglob('*')) if p.is_file()}
    (destination / 'delivery-manifest.json').write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
    return destination


def make_archive(directory, destination):
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(directory.rglob('*')):
            if path.is_file():
                archive.write(path, Path(directory.name) / path.relative_to(directory))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory')
    parser.add_argument('--zip')
    args = parser.parse_args()
    result = assemble(args.directory)
    if args.zip:
        make_archive(result, args.zip)
    print(result)
