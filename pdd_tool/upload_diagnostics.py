"""Passive upload failure evidence: no headers, cookies or request bodies."""
from pathlib import Path
import struct
from urllib.parse import urlsplit

from .core import write_json
from .diagnostics import diagnostic_folder


def file_facts(path):
    data=path.read_bytes()
    result={'name':path.name,'bytes':len(data)}
    if data.startswith(b'\x89PNG\r\n\x1a\n') and len(data)>=24:
        result.update(format='PNG',width=int.from_bytes(data[16:20],'big'),height=int.from_bytes(data[20:24],'big'))
    elif data.startswith(b'\xff\xd8'):
        result['format']='JPEG'
        i=2
        while i+4<len(data):
            if data[i]!=255:
                break
            marker=data[i+1];i+=2
            if marker in {0xd8,0xd9}:
                continue
            size=int.from_bytes(data[i:i+2],'big')
            if size<2 or i+size>len(data):
                break
            if marker in {0xc0,0xc1,0xc2,0xc3,0xc5,0xc6,0xc7,0xc9,0xca,0xcb,0xcd,0xce,0xcf} and size>=7:
                height,width=struct.unpack('>HH',data[i+3:i+7]);result.update(width=width,height=height)
                break
            i+=size
    return result


class UploadTrace:
    def __init__(self, page):
        self.page, self.events = page, []

    def record(self, request, **details):
        if len(self.events)>=50 or request.method!='POST' or request.resource_type not in {'xhr','fetch'}:
            return
        parts=urlsplit(request.url)
        # Only routing metadata, never URL queries or upload payloads.
        self.events.append({'host':parts.hostname,'path':parts.path[:180],**details})

    def response(self, response):
        if response.status>=400:
            self.record(response.request,http_status=response.status)

    def failed(self, request):
        self.record(request,failed=True)

    def __enter__(self):
        self.page.on('response',self.response)
        self.page.on('requestfailed',self.failed)
        return self

    def __exit__(self,*args):
        self.page.remove_listener('response',self.response)
        self.page.remove_listener('requestfailed',self.failed)

    def save(self, prepared, kind, error):
        files=[]
        for url in prepared['main_urls' if kind=='main' else 'detail_urls']:
            path=Path(prepared['files'][url])
            files.append(file_facts(path))
        folder=diagnostic_folder(Path(__file__).resolve().parent.parent/'data/merchant-step1')
        report={'goods_id':prepared.get('goods_id'),'kind':kind,'error_code':getattr(error,'code',type(error).__name__),
                'network_failures':self.events,'files':files,'automatic_retry':False}
        folder.mkdir(parents=True,exist_ok=True)
        write_json(folder/f'{kind}-upload-failure.json',report)
        return report
