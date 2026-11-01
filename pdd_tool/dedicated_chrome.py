"""User-requested Chrome window with a persistent, application-owned profile."""
from pathlib import Path
import json
import re
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit

from .core import ToolError


class DedicatedChrome:
    OPEN_URL = 'https://mms.pinduoduo.com/goods/goods_list'

    def __init__(self, data):
        self.profile = Path(data).resolve() / 'chrome-profile'
        self.lock = threading.RLock()
        self.process = None

    def endpoint(self):
        """Match Chrome's port AND unique browser ID; stale files cannot select another browser."""
        try:
            lines = (self.profile / 'DevToolsActivePort').read_text(encoding='utf-8').splitlines()
            port = int(lines[0])
            browser_id = lines[1]
            if not 0 < port < 65536 or not re.fullmatch(r'/devtools/browser/[a-zA-Z0-9-]+', browser_id):
                return None
            endpoint = f'http://127.0.0.1:{port}'
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(endpoint + '/json/version', timeout=1) as response:
                info = json.loads(response.read(16384))
            websocket = urlsplit(info.get('webSocketDebuggerUrl', ''))
            if (websocket.scheme == 'ws' and websocket.hostname in {'127.0.0.1', 'localhost', '::1'}
                    and websocket.port == port and websocket.path == browser_id):
                return endpoint
        except (OSError, ValueError, IndexError, TypeError):
            pass
        return None

    def require_endpoint(self):
        endpoint = self.endpoint()
        if not endpoint:
            raise ToolError('LOCAL_LOGIN_SOURCE_REQUIRED', '专用Chrome尚未连接或已关闭，请点击“浏览器连接 → 一键打开专用Chrome”，在专用窗口登录后重试。')
        return endpoint

    def open(self, executable):
        with self.lock:
            if self.endpoint():
                return {'message': '专用Chrome已连接，请切换到该窗口；首次使用请自行登录拼多多。', 'connected': True, 'reused': True}
            executable = Path(executable)
            if not executable.is_absolute() or not executable.is_file():
                raise ToolError('BROWSER_EXECUTABLE_MISSING', '未找到已安装的Chrome。')
            self.profile.mkdir(parents=True, exist_ok=True)
            # Chrome chooses an unused port and advertises it in this dedicated directory.
            # Never reuse, copy, or unlock the user's normal Chrome profile.
            command = [str(executable), f'--user-data-dir={self.profile}',
                       '--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1',
                       '--no-first-run', '--no-default-browser-check', self.OPEN_URL]
            try:
                self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                raise ToolError('LOCAL_CHROME_OPEN_FAILED', '无法打开专用Chrome，请检查Chrome安装及程序目录写入权限。') from None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self.endpoint():
                    return {'message': '专用Chrome已打开并连接。首次请在新窗口登录拼多多，以后会复用登录状态。', 'connected': True, 'reused': False}
                time.sleep(.2)
            raise ToolError('CDP_CONNECTION_FAILED', '专用Chrome尚未准备好，请检查是否有Chrome启动提示，稍后再次点击“一键打开专用Chrome”。')
