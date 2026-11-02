"""Export only this chat's visible messages; never copy raw session/tool logs."""
import argparse
from collections import Counter
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
import re

ROOT=Path(__file__).resolve().parents[1]
LOCAL_TZ=timezone(timedelta(hours=8))


def export(session,thread_id):
    messages=[];images=0;compactions=0;contexts=0;seen=set();attachments=set();redactions=Counter()
    def redact(text):
        patterns=[
            ('private_keys',r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z ]+ )?PRIVATE KEY-----','[私钥已隐去]'),
            ('access_tokens',r'\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b','[访问密钥已隐去]'),
            ('license_codes',r'PDD1\.[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]{60,}','[授权码已隐去]'),
            ('cookie_headers',r'(?im)^(\s*(?:cookie|set-cookie|authorization)\s*:\s*)[^\r\n]+',r'\1[登录信息已隐去]'),
            ('quoted_credentials',r'''(?i)(["']?(?:access_token|refresh_token|app_secret|client_secret|PDDAccessToken|pdd_user_uin|pdd_user_id|api_key)["']?\s*[:=]\s*)(["'])[^"'\r\n]{8,}\2''',r'\1"[敏感值已隐去]"'),
            ('secret_query_values',r'(?i)([?&](?:access_token|token|pxq_secret_key|password|secret|_oak_share_ticket|share_oak_ticket|share_oak_rcto|share_uin|refer_share_uin|uin|refer_share_id|_x_share_id)=)[^&\s<>"\)]+',r'\1[敏感值已隐去]'),
            ('local_user_paths',r'(?i)C:(?:[\\/])+Users(?:[\\/])+[^\\/\s<>"\)]+','[本机用户目录]'),
        ]
        for category,pattern,replacement in patterns:
            text,count=re.subn(pattern,replacement,text);redactions[category]+=count
        return text
    with Path(session).open(encoding='utf-8') as stream:
        first=json.loads(next(stream))
        if first.get('type')!='session_meta' or first.get('payload',{}).get('id')!=thread_id:
            raise ValueError('Session identity mismatch')
        for line in stream:
            record=json.loads(line);value=record.get('payload',{})
            if record.get('type')=='compacted':compactions+=1
            if record.get('type')!='response_item' or value.get('type')!='message':continue
            role=value.get('role')
            if role not in {'user','assistant'}:continue
            if value.get('phase') in {'analysis','reasoning'} or value.get('channel') in {'analysis','reasoning'}:continue
            parts=value.get('content',[])
            text='\n'.join(part.get('text','') for part in parts if part.get('type') in {'input_text','output_text'})
            image_count=sum(part.get('type') in {'input_image','image','output_image'} for part in parts)
            for tag in ['environment_context','in-app-browser-context','skills_instructions','app-context','turn_aborted','external_codex_apps_open_page']:
                text,count=re.subn(r'<'+tag+r'\b[^>]*>[\s\S]*?</'+tag+r'>','',text,flags=re.I)
                contexts+=count
            if text.lstrip().startswith('# AGENTS.md instructions for '):contexts+=1;continue
            text=text.strip()
            if not text:continue
            ident=value.get('id')
            if ident and ident in seen:continue
            if ident:seen.add(ident)
            attachments.update(re.findall(r'codex-clipboard-[0-9a-f-]+\.png',text,re.I))
            messages.append({'id':ident or f'message-{len(messages)+1}',
                'timestamp_utc':record['timestamp'],'role':role,'phase':value.get('phase'),
                'text':redact(text),'image_attachments_omitted':image_count})
    # Snapshot ends at the user's upload request, excluding this turn's ongoing work.
    last_user=max(i for i,message in enumerate(messages) if message['role']=='user')
    messages=messages[:last_user+1]
    counts=Counter(message['role'] for message in messages)
    images=sum(message['image_attachments_omitted'] for message in messages)
    metadata={'schema':'redacted-conversation-backup/v1','thread_id':thread_id,
        'thread_title':'商品采集与草稿工具','generated_at':datetime.now(LOCAL_TZ).isoformat(timespec='seconds'),
        'source_kind':'this_thread_local_session_visible_messages','message_count':len(messages),
        'role_counts':dict(counts),'first_message_utc':messages[0]['timestamp_utc'],
        'last_message_utc':messages[-1]['timestamp_utc'],'cutoff':'本次代码和对话上传请求',
        'original_messages_recovered_despite_compaction':True,'compaction_records_not_exported':compactions,
        'app_context_messages_omitted':contexts,'image_parts_omitted':images,'redactions':dict(redactions),
        'excluded':['system/developer instructions','reasoning','tool calls and outputs','app context',
                    'image binary data','attachment file contents','browser credentials','project runtime data'],
        'note':'来自指定聊天日志中的逐条可见文字，不根据摘要补写原文；历史回复不代表当前功能验收状态。'}
    def write_json(path,value):path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
    write_json(ROOT/'conversation.json',{'metadata':metadata,'messages':messages})
    lines=['# 拼多多项目聊天记录（脱敏备份）','',
        '> 来源：本次聊天的逐条可见文字，截止本次上传请求。隐去本机用户路径和敏感凭据；不包含附件本体、工具输出或内部推理。','',
        f'导出时间：{metadata["generated_at"]}',f'消息数量：{len(messages)}（用户 {counts["user"]}，助手 {counts["assistant"]}）','',
        '以下为历史对话原文，包含后来已纠正的判断和未实现的方案；请以 README 和当前代码为准。','']
    for index,message in enumerate(messages,1):
        stamp=datetime.fromisoformat(message['timestamp_utc'].replace('Z','+00:00')).astimezone(LOCAL_TZ).strftime('%Y-%m-%d %H:%M:%S')
        lines.extend([f'## {index:03} · {"用户" if message["role"]=="user" else "助手"} · {stamp}（北京时间）','',message['text'],''])
    (ROOT/'conversation.md').write_text('\n'.join(line.rstrip() for line in '\n'.join(lines).split('\n')),encoding='utf-8',newline='\n')
    old_attachments=ROOT/'attachments.md'
    if old_attachments.exists():
        attachments.update(line[2:].strip() for line in old_attachments.read_text(encoding='utf-8').splitlines() if line.startswith('- '))
    old_attachments.write_text('# 附件引用\n\n仅保存可见文件名；图片、粘贴文件、EXE 及其他附件本体不在对话备份中。\n\n'+''.join('- '+name+'\n' for name in sorted(attachments)),encoding='utf-8',newline='\n')
    metadata['archive_sha256']={name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in ['conversation.json','conversation.md','attachments.md']}
    write_json(ROOT/'manifest.json',metadata)
    print(json.dumps({'message_count':len(messages),'roles':dict(counts),'redactions':dict(redactions),'cutoff':metadata['last_message_utc']},ensure_ascii=False))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--session',required=True);parser.add_argument('--thread-id',required=True)
    args=parser.parse_args();export(args.session,args.thread_id)
