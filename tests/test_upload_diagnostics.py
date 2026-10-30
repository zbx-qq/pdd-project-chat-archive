import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from pdd_tool.core import ToolError
from pdd_tool.diagnostics import diagnostic_scope
from pdd_tool.upload_diagnostics import UploadTrace, file_facts


class UploadDiagnosticTests(unittest.TestCase):
    def test_upload_failure_metadata_does_not_keep_query_body_or_headers(self):
        trace=UploadTrace(None)
        request=SimpleNamespace(method='POST',resource_type='xhr',
                                url='https://upload.example.test/image?access_token=secret',
                                headers={'Cookie':'secret'},post_data='secret')
        trace.response(SimpleNamespace(status=429,request=request))
        trace.failed(request)
        self.assertEqual(trace.events[0],{'host':'upload.example.test','path':'/image','http_status':429})
        self.assertNotIn('secret',json.dumps(trace.events))
        with tempfile.TemporaryDirectory() as root,diagnostic_scope(root):
            path=Path(root)/'fixture.png'
            path.write_bytes(b'\x89PNG\r\n\x1a\n'+b'\x00\x00\x00\rIHDR'+(640).to_bytes(4,'big')+(960).to_bytes(4,'big'))
            self.assertEqual(file_facts(path)['width'],640)
            report=trace.save({'goods_id':'fixture','detail_urls':['test'],'files':{'test':str(path)}},
                             'detail',ToolError('FILL_UPLOAD_REJECTED','上传失败'))
            self.assertFalse(report['automatic_retry'])
            self.assertEqual(report['files'][0]['height'],960)
            self.assertTrue((Path(root)/'detail-upload-failure.json').exists())

    def test_get_requests_and_success_responses_are_not_recorded(self):
        trace=UploadTrace(None)
        request=SimpleNamespace(method='GET',resource_type='image',url='https://example.test/x')
        trace.failed(request)
        trace.response(SimpleNamespace(status=200,request=request))
        self.assertEqual(trace.events,[])
