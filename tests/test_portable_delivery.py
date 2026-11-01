import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from pdd_tool.core import ToolError
from pdd_tool.licensing import create_manager, default_data, encode, issuer_key


class PortableLicenseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data = self.root / 'admin' / 'data'
        private = issuer_key(self.data)
        public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        (self.root / 'license-public.json').write_text(json.dumps({'public_key': encode(public)}))
        self.buyer = self.root / 'buyer' / 'PddWorkbench.exe'
        self.buyer.parent.mkdir()
        self.buyer.touch()
        for mock in [patch.object(sys, 'frozen', True, create=True),
                     patch.object(sys, 'executable', str(self.root / 'admin' / 'PddAdmin.exe')),
                     patch('pdd_tool.licensing.__file__', str(self.root / 'licensing.py'))]:
            mock.start()
            self.addCleanup(mock.stop)

    def test_admin_uses_existing_key_and_relative_buyer(self):
        self.assertEqual(default_data(seller=True), self.data)
        manager = create_manager(self.data, seller=True)
        self.assertTrue(manager.status()['can_issue'])
        self.assertTrue(manager.status()['package_ready'])
        self.assertEqual(manager.package, self.buyer)

    def test_buyer_remains_locked_even_if_private_key_is_present(self):
        manager = create_manager(self.data)
        self.assertFalse(manager.status()['active'])
        self.assertFalse(manager.status()['can_issue'])

    def test_missing_admin_key_does_not_create_replacement(self):
        missing = self.root / 'missing'
        with self.assertRaises(ToolError) as error:
            create_manager(missing, seller=True)
        self.assertEqual(error.exception.code, 'ISSUER_KEY_MISSING')
        self.assertFalse(missing.exists())

    def test_mismatched_admin_key_is_rejected(self):
        other = self.root / 'other'
        issuer_key(other)
        with self.assertRaises(ToolError) as error:
            create_manager(other, seller=True)
        self.assertEqual(error.exception.code, 'ISSUER_KEY_MISMATCH')
