"""Loopback-only H5 HTTP server; no account passwords or external services."""
from __future__ import annotations

import argparse
import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .core import ToolError
from .web_service import WebService


STATIC=Path(__file__).with_name('web')
BODY_LIMIT=2*1024*1024


def create_server(service,port=8877):
    token=secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        server_version='PddLocal/0.1'

        def log_message(self,*args):pass

        def response(self,status,body,content_type='application/json; charset=utf-8',download=False):
            if not isinstance(body,bytes):body=json.dumps(body,ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type',content_type)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            if download:self.send_header('Content-Disposition','attachment; filename="PddWorkbench.exe"')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' https://img.pddpic.com data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            try:self.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError):pass

        def allowed(self,api=False):
            port=self.server.server_port
            if self.headers.get('Host') not in {f'127.0.0.1:{port}',f'localhost:{port}'}:
                self.response(403,{'error':'HOST_REJECTED','message':'仅允许从本机地址访问。'});return False
            origin=self.headers.get('Origin')
            if origin and origin not in {f'http://127.0.0.1:{port}',f'http://localhost:{port}'}:
                self.response(403,{'error':'ORIGIN_REJECTED','message':'不接受其他网站发起的操作。'});return False
            if api and not hmac.compare_digest(self.headers.get('X-PDD-Token',''),token):
                self.response(403,{'error':'SESSION_REQUIRED','message':'页面会话已失效，请刷新工作台。'});return False
            return True

        def do_GET(self):
            path=urlsplit(self.path).path
            if not self.allowed(path.startswith('/api/')):return
            try:
                if path=='/':
                    body=(STATIC/'index.html').read_text(encoding='utf-8').replace('__LOCAL_SESSION_TOKEN__',token)
                    return self.response(200,body.encode('utf-8'),'text/html; charset=utf-8')
                if path in {'/app.js','/license.js','/style.css'}:
                    return self.response(200,(STATIC/path[1:]).read_bytes(),
                                         'text/javascript; charset=utf-8' if path.endswith('.js') else 'text/css; charset=utf-8')
                if path=='/api/state':return self.response(200,service.state())
                if path=='/api/license/status':return self.response(200,service.license_status())
                if path=='/api/license/download':
                    manager=service.license_manager
                    if not manager or not manager.status()['can_issue']:
                        raise ToolError('LICENSE_ISSUER_REQUIRED','仅卖方管理版可以下载买家程序。')
                    if not manager.package or not manager.package.is_file():
                        raise ToolError('PACKAGE_NOT_READY','买家程序尚未打包，请先运行打包脚本。')
                    return self.response(200,manager.package.read_bytes(),'application/octet-stream',download=True)
                if path.startswith('/api/products/'):
                    return self.response(200,service.product(path.removeprefix('/api/products/')))
                self.response(404,{'error':'NOT_FOUND','message':'没有找到这个页面。'})
            except ToolError as error:self.response(400,{'error':error.code,'message':str(error)})
            except Exception:self.response(500,{'error':'INTERNAL_ERROR','message':'读取失败，请查看本机运行记录。'})

        def do_POST(self):
            if not self.allowed(True):return
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=BODY_LIMIT:raise ToolError('BODY_LIMIT','请求内容为空或过大。')
                if self.headers.get_content_type()!='application/json':raise ToolError('JSON_REQUIRED','请求必须为JSON。')
                body=json.loads(self.rfile.read(length))
                if not isinstance(body,dict):raise ToolError('JSON_REQUIRED','请求必须为对象。')
                path=urlsplit(self.path).path
                exempt=path in {'/api/license/activate','/api/license/issue'} or (path.startswith('/api/jobs/') and path.endswith('/cancel'))
                if not exempt:service.require_license()
                if path in {'/api/license/activate','/api/license/issue'}:
                    manager=service.license_manager
                    if not manager:raise ToolError('LICENSE_UNAVAILABLE','当前环境未配置授权。')
                    result=manager.activate(body.get('code')) if path.endswith('/activate') else manager.issue(body.get('expires_at'))
                elif path=='/api/license/shop':result=service.configure_shop(body.get('store_name'))
                elif path=='/api/collect':result=service.collect(body.get('urls'))
                elif path=='/api/edits/preview':result=service.preview_edits(body.get('goods_ids'),body.get('rules'))
                elif path=='/api/edits/apply':result=service.apply_edits(body.get('preview_id'))
                elif path=='/api/edits/reset':result=service.reset_edits(body.get('goods_ids'))
                elif path=='/api/drafts/preview':result=service.preview_drafts(body.get('goods_ids'),body.get('shipping',''),body.get('dispatch',''))
                elif path=='/api/drafts/commit':result=service.commit_drafts(body.get('preview_id'),body.get('confirmed'))
                elif path=='/api/products/delete':result=service.delete_products(body.get('goods_ids'),body.get('confirmed'))
                elif path=='/api/merchant/preview':result=service.preview_merchant(body.get('goods_ids'),body.get('mode'),body.get('authorize',False))
                elif path=='/api/merchant/commit':result=service.commit_merchant(body.get('preview_id'),body.get('confirmed'))
                elif path=='/api/browser/settings':
                    from .browser import launch_options
                    from .browser_attach import open_chrome_connection_settings
                    open_chrome_connection_settings(launch_options({})['executable_path'])
                    result={'message':'已请求普通Chrome打开连接设置，请勾选允许远程调试，并允许连接请求。'}
                elif path.startswith('/api/jobs/') and path.endswith('/cancel'):
                    result=service.cancel(path.split('/')[3])
                elif path.startswith('/api/jobs/') and path.endswith('/retry'):
                    result=service.retry(path.split('/')[3])
                else:return self.response(404,{'error':'NOT_FOUND','message':'没有找到这个操作。'})
                self.response(200,result)
            except (ToolError,ValueError,TypeError) as error:
                self.response(403 if getattr(error,'code','') in {'LICENSE_REQUIRED','LICENSE_EXPIRED'} else 400,{'error':getattr(error,'code','INVALID_INPUT'),
                                   'message':str(error) if isinstance(error,ToolError) else '输入内容不正确，请检查后再试。'})
            except Exception:self.response(500,{'error':'INTERNAL_ERROR','message':'操作失败，请查看本机运行记录。'})

    server=ThreadingHTTPServer(('127.0.0.1',port),Handler)
    server.daemon_threads=True
    return server


def open_workbench(url):
    import subprocess
    from .browser import launch_options
    try:
        subprocess.Popen([launch_options({})['executable_path'],url],stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,shell=False)
    except (OSError,ToolError):print('请在Chrome地址栏打开上面的本机地址。',flush=True)


def main(argv=None):
    import sys
    from .licensing import default_data,create_manager
    parser=argparse.ArgumentParser(description='拼多多本地H5工作台')
    parser.add_argument('--data',default=str(default_data()))
    parser.add_argument('--port',type=int,default=8878 if getattr(sys,'frozen',False) else 8877)
    parser.add_argument('--no-open',action='store_true')
    args=parser.parse_args(argv)
    # A second double-click must not mark an already-running service's jobs as
    # interrupted before discovering that its port is occupied.
    if args.port:
        import socket
        try:
            with socket.socket() as probe:probe.bind(('127.0.0.1',args.port))
        except OSError:
            print(f'端口{args.port}正在使用；工作台已启动时请直接打开http://127.0.0.1:{args.port}。',flush=True)
            if not args.no_open:
                import urllib.request
                try:
                    with urllib.request.urlopen(f'http://127.0.0.1:{args.port}/',timeout=2) as response:html=response.read(20000).decode('utf-8')
                    if 'name="pdd-session"' in html and '<title>商品采集工作台</title>' in html:
                        open_workbench(f'http://127.0.0.1:{args.port}')
                except (OSError,UnicodeError):pass
            return 2
    manager=create_manager(args.data)
    config=Path(args.data)/'config.local.json' if getattr(sys,'frozen',False) else None
    service=WebService(args.data,config,license_manager=manager)
    try:
        server=create_server(service,args.port)
    except OSError:
        service.close()
        print(f'端口{args.port}正在使用，请关闭旧工作台或指定其他端口。',flush=True)
        return 2
    url=f'http://127.0.0.1:{server.server_port}'
    print(f'本地工作台：{url}\n仅保存草稿，不正式发布。关闭服务请按Ctrl+C。',flush=True)
    if not args.no_open:
        open_workbench(url)
    try:server.serve_forever(poll_interval=.25)
    except KeyboardInterrupt:pass
    finally:
        service.close();server.server_close()
    return 0
