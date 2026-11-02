"""Ensure user-approved chat exports omit tools, internal context and credentials."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.export_conversation import export


class ConversationExportTests(unittest.TestCase):
    def test_visible_messages_exported_with_sensitive_query_values_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / 'session.jsonl'
            records = [{'type': 'session_meta', 'payload': {'id': 'test-thread'}}]

            def message(role, text, **fields):
                return {'timestamp': '2026-11-02T11:21:57.250Z', 'type': 'response_item',
                        'payload': {'type': 'message', 'role': role, **fields,
                                    'content': [{'type': 'input_text' if role == 'user' else 'output_text',
                                                 'text': text}]}}

            records.extend([
                message('user', 'https://mobile.yangkeduo.com/goods.html?goods_id=123'
                        '&pxq_secret_key=secret-value&_oak_share_ticket=private-ticket'
                        '&share_oak_rcto=private-rcto&share_uin=private-user'),
                message('developer', 'internal developer instructions'),
                message('assistant', 'internal reasoning phase', phase='analysis'),
                message('assistant', 'internal reasoning channel', channel='analysis'),
                {'type': 'response_item', 'payload': {'type': 'function_call_output',
                                                     'output': 'private tool output'}},
                message('assistant', '已经说明当前保存未跑通。', phase='final_answer'),
                message('user', '把代码和聊天都上传GitHub'),
                message('assistant', 'cutoff commentary', phase='commentary'),
            ])
            session.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in records), encoding='utf-8')
            with patch('tools.export_conversation.ROOT', root), redirect_stdout(io.StringIO()):
                export(session, 'test-thread')
            archive = json.loads((root / 'conversation.json').read_text(encoding='utf-8'))
            self.assertEqual(len(archive['messages']), 3)
            self.assertIn('goods_id=123', archive['messages'][0]['text'])
            for name in ['conversation.md', 'conversation.json', 'manifest.json']:
                content = (root / name).read_text(encoding='utf-8')
                for excluded in ['secret-value', 'private-ticket', 'private-rcto', 'private-user',
                                 'internal developer instructions', 'internal reasoning phase',
                                 'internal reasoning channel', 'private tool output', 'cutoff commentary']:
                    self.assertNotIn(excluded, content)
            self.assertEqual(archive['metadata']['redactions']['secret_query_values'], 4)

    def test_different_thread_is_not_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            session = root / 'session.jsonl'
            session.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'other-thread'}}),
                               encoding='utf-8')
            with patch('tools.export_conversation.ROOT', root):
                with self.assertRaisesRegex(ValueError, 'identity mismatch'):
                    export(session, 'test-thread')
            self.assertFalse((root / 'conversation.json').exists())
