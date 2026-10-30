"""Exercise packaged activation/expiry against disposable data, without Chrome."""
from pathlib import Path
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from pdd_tool.licensing import create_manager


def main():
    exe=ROOT/'release'/'PddWorkbench.exe'
    with tempfile.TemporaryDirectory(prefix='pdd-exe-license-') as directory:
        data=Path(directory)/'data'
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        with (ROOT/'data'/'license-exe-smoke.log').open('w',encoding='utf-8') as log:
            process=subprocess.Popen([str(exe),'--data',str(data),'--port',str(port),'--no-open'],
                stdout=log,stderr=log,creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                url=f'http://127.0.0.1:{port}'
                deadline=time.monotonic()+30
                while True:
                    try:
                        with urllib.request.urlopen(url,timeout=1) as response:html=response.read().decode()
                        break
                    except (OSError,urllib.error.URLError):
                        if time.monotonic()>=deadline:raise RuntimeError('EXE startup timed out')
                        time.sleep(.2)
                token=re.search(r'name="pdd-session" content="([^"]+)"',html)[1]
                def request(path,body=None):
                    headers={'X-PDD-Token':token}
                    if body is not None:headers['Content-Type']='application/json'
                    with urllib.request.urlopen(urllib.request.Request(url+path,data=None if body is None else json.dumps(body).encode(),headers=headers),timeout=5) as response:
                        return json.load(response)
                def blocked():
                    try:request('/api/collect',{'urls':'https://mobile.yangkeduo.com/goods.html?goods_id=999003'})
                    except urllib.error.HTTPError as error:
                        assert error.code==403;error.close()
                    else:raise AssertionError('unlicensed collection was accepted')
                status=request('/api/license/status')
                assert not status['active'] and not status['can_issue']
                blocked()
                seller=create_manager(ROOT/'data')
                code=seller.issue(datetime.fromtimestamp(time.time()+4,timezone.utc).isoformat())['code']
                assert request('/api/license/activate',{'code':code})['active']
                request('/api/license/shop',{'store_name':'合成测试店铺'})
                deadline=time.monotonic()+8
                while request('/api/license/status')['active']:
                    if time.monotonic()>deadline:raise AssertionError('expired license remained active')
                    time.sleep(.2)
                blocked()
                renewal=seller.issue(datetime.fromtimestamp(time.time()+60,timezone.utc).isoformat())['code']
                assert request('/api/license/activate',{'code':renewal})['active']
                state=request('/api/state')
                assert not state['jobs'] and not state['products']
                assert not list(data.rglob('*private*'))
                print('EXE smoke passed: locked, activated, expired, stopped, renewed; no browser/jobs/customer data touched.')
            finally:
                # One-file bootloader has a child. Stop ONLY this EXE with this
                # unique temporary --data path, then let TemporaryDirectory clean up.
                command=("$taskExe='"+str(exe).replace("'","''")+"';$taskData='"+str(data).replace("'","''")+"';"
                    "$owned=Get-CimInstance Win32_Process -Filter \"Name='PddWorkbench.exe'\" | "
                    "Where-Object {$_.ExecutablePath -eq $taskExe -and $_.CommandLine.Contains($taskData)};"
                    "foreach($item in $owned){Stop-Process -Id $item.ProcessId -ErrorAction SilentlyContinue}")
                subprocess.run(['powershell','-NoProfile','-Command',command],check=True,creationflags=subprocess.CREATE_NO_WINDOW)
                process.wait(timeout=10)


if __name__=='__main__':main()
