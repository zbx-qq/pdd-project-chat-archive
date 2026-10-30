"""Build one customer EXE. The issuer private key and local shop/data never ship."""
from pathlib import Path
import hashlib
import json
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization
from pdd_tool.licensing import issuer_key, encode


def main():
    if sys.platform != 'win32':
        raise SystemExit('请在 Windows 上运行打包脚本。')
    private = issuer_key(ROOT / 'data')
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    policy = ROOT / 'build' / 'license-public.json'
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(json.dumps({'public_key': encode(public)}), encoding='utf-8')
    command = [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--onefile', '--console',
               '--name', 'PddWorkbench', '--distpath', str(ROOT / 'release'),
               '--workpath', str(ROOT / 'build' / 'pyinstaller'), '--specpath', str(ROOT / 'build'),
               '--paths', str(ROOT), '--add-data', f'{ROOT / "pdd_tool" / "web"}:pdd_tool/web',
               '--add-data', f'{policy}:pdd_tool', '--collect-data', 'playwright',
               '--hidden-import', 'merchant_step1']
    for asset in (ROOT / 'pdd_tool').glob('*.js'):
        command.extend(['--add-data', f'{asset}:pdd_tool'])
    command.append(str(ROOT / 'customer_app.py'))
    subprocess.run(command, cwd=ROOT, check=True)
    package = ROOT / 'release' / 'PddWorkbench.exe'
    metadata = {'filename': package.name, 'bytes': package.stat().st_size,
                'sha256': hashlib.sha256(package.read_bytes()).hexdigest(),
                'issuer': hashlib.sha256(public).hexdigest()[:16]}
    (ROOT / 'release' / 'build-info.json').write_text(json.dumps(metadata, indent=2), encoding='utf-8')
    print(f'已生成买家程序：{package}', flush=True)
    print('回到前台的“授权使用”，即可下载程序、生成客户授权码。', flush=True)


if __name__ == '__main__':
    main()
