"""Offline, signed, expiring licenses. Only the seller retains the signing key."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .core import ToolError

APP_ID = 'pdd-workbench-v1'


def encode(value):
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')


def decode(value):
    return base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def issuer_key(data):
    """Initialize once, outside all packaged files. Never replace an existing key."""
    path = Path(data) / 'license-issuer' / 'issuer-private.key'
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        key = Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
        try:
            with path.open('xb') as stream:
                stream.write(key)
        except FileExistsError:
            pass
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())


class LicenseManager:
    def __init__(self, public_key, activation_file, *, private_key=None, package=None, clock=time.time):
        self.public_bytes = bytes(public_key)
        self.public_key = Ed25519PublicKey.from_public_bytes(self.public_bytes)
        self.issuer_id = hashlib.sha256(self.public_bytes).hexdigest()[:16]
        self.activation_file = Path(activation_file)
        self.private_key = private_key
        self.package = Path(package) if package else None
        self.clock = clock
        self.lock = threading.RLock()
        self.payload = None
        self.load_error = None
        if self.activation_file.exists():
            try:
                value = json.loads(self.activation_file.read_text(encoding='utf-8'))
                self.payload = self.verify(value['code'])
            except (ToolError, OSError, ValueError, KeyError, TypeError):
                self.load_error = '授权文件无效，请重新输入授权码。'

    def verify(self, code):
        try:
            if not isinstance(code, str) or len(code) > 4096:
                raise ValueError()
            parts = code.strip().split('.')
            if len(parts) != 3 or parts[0] != 'PDD1':
                raise ValueError()
            data, signature = decode(parts[1]), decode(parts[2])
            self.public_key.verify(signature, data)
            payload = json.loads(data)
            if (payload['app'] != APP_ID or payload['issuer'] != self.issuer_id
                    or payload['version'] != 1):
                raise ValueError()
            expiry = datetime.fromisoformat(payload['expires_at'])
            if expiry.tzinfo is None:
                raise ValueError()
            payload['_expiry'] = expiry.timestamp()
            return payload
        except (InvalidSignature, ValueError, KeyError, TypeError, UnicodeError, OverflowError):
            raise ToolError('LICENSE_INVALID', '授权码无效，请检查是否复制完整，或向卖方重新获取。') from None

    def status(self):
        with self.lock:
            if self.private_key is not None:
                return {'active': True, 'can_issue': True,
                        'expires_at': None, 'code': 'LICENSE_SELLER', 'message': '卖方管理版，可生成客户授权码。',
                        'package_ready': bool(self.package and self.package.is_file())}
            payload = self.payload
            if payload is None:
                return {'active': False, 'can_issue': False, 'expires_at': None,
                        'code': 'LICENSE_REQUIRED', 'message': self.load_error or '尚未激活，请输入授权码。'}
            active = self.clock() < payload['_expiry']
            return {'active': active, 'can_issue': False,
                    'license_id': payload['id'], 'expires_at': payload['expires_at'],
                    'code': 'LICENSE_ACTIVE' if active else 'LICENSE_EXPIRED',
                    'message': '授权有效，可以使用。' if active else '授权已到期，任务已停止。请输入续期授权码。'}

    def require(self):
        status = self.status()
        if not status['active']:
            raise ToolError(status['code'], status['message'])

    def activate(self, code):
        payload = self.verify(code)
        if self.clock() >= payload['_expiry']:
            raise ToolError('LICENSE_EXPIRED', '这个授权码已到期，请向卖方获取续期授权码。')
        with self.lock:
            atomic_json(self.activation_file, {'code': code.strip()})
            self.payload, self.load_error = payload, None
        return self.status()

    def issue(self, expires_at):
        if self.private_key is None:
            raise ToolError('LICENSE_ISSUER_REQUIRED', '仅卖方管理版可以生成授权码。')
        try:
            expiry = datetime.fromisoformat(expires_at)
            if expiry.tzinfo is None or expiry.timestamp() <= self.clock():
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise ToolError('LICENSE_EXPIRY_INVALID', '请选择未来的到期时间。') from None
        payload = {'app': APP_ID, 'version': 1, 'issuer': self.issuer_id, 'id': uuid.uuid4().hex,
                   # A fixed compatibility value keeps new codes usable by
                   # previously distributed EXEs that required this field.
                   'customer': '授权用户', 'expires_at': expiry.astimezone(timezone.utc).isoformat(),
                   'issued_at': datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()}
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        code = 'PDD1.' + encode(data) + '.' + encode(self.private_key.sign(data))
        return {'code': code, 'expires_at': payload['expires_at']}


def default_data(*, seller=False):
    if getattr(sys, 'frozen', False):
        if seller:
            return Path(sys.executable).resolve().parent / 'data'
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'PddWorkbench'
    return Path(__file__).resolve().parent.parent / 'data'


def create_manager(data, *, seller=False):
    if getattr(sys, 'frozen', False):
        policy = json.loads(Path(__file__).with_name('license-public.json').read_text(encoding='utf-8'))
        public = decode(policy['public_key'])
        if seller:
            key_path = Path(data) / 'license-issuer' / 'issuer-private.key'
            if not key_path.is_file():
                raise ToolError('ISSUER_KEY_MISSING', '管理端签名私钥缺失，请恢复交付包中的 admin/data/license-issuer；不会自动更换签名。')
            private = Ed25519PrivateKey.from_private_bytes(key_path.read_bytes())
            actual = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            if actual != public:
                raise ToolError('ISSUER_KEY_MISMATCH', '管理端私钥与程序公钥不匹配，请恢复同一套交付文件。')
            return LicenseManager(public, Path(data) / 'license-activation.json', private_key=private,
                                  package=Path(sys.executable).resolve().parent.parent / 'buyer' / 'PddWorkbench.exe')
        return LicenseManager(public, Path(data) / 'license-activation.json')
    private = issuer_key(data)
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return LicenseManager(public, Path(data) / 'license-activation.json', private_key=private,
                          package=Path(__file__).resolve().parent.parent / 'release' / 'PddWorkbench.exe')
