"""Read recorded Antigravity generation usage from local SQLite, without credentials.

The protobuf layout is an internal, version-dependent format. Only records with
an explicit generation timestamp and usable model usage are attributed to a day.
See https://github.com/getagentseal/codeburn/blob/main/docs/providers/antigravity.md
"""
import sqlite3
from collections import Counter
from datetime import datetime, time as dt_time
from pathlib import Path

MAX_BLOB = 16 * 1024 * 1024

def fields(data):
    if not isinstance(data, bytes) or len(data)>MAX_BLOB:
        raise ValueError('invalid protobuf size')
    pos=0
    def varint(pos):
        value=0
        for shift in range(0,70,7):
            if pos>=len(data):raise ValueError('truncated varint')
            byte=data[pos];pos+=1;value|=(byte&127)<<shift
            if byte<128:return value,pos
        raise ValueError('oversized varint')
    out=[]
    while pos<len(data):
        key,pos=varint(pos);number,wire=key>>3,key&7
        if not number:raise ValueError('invalid field')
        if wire==0:value,pos=varint(pos)
        elif wire==2:
            length,pos=varint(pos)
            if length>len(data)-pos:raise ValueError('truncated field')
            value=data[pos:pos+length];pos+=length
        elif wire in (1,5):
            length=8 if wire==1 else 4
            if pos+length>len(data):raise ValueError('truncated field')
            value=data[pos:pos+length];pos+=length
        else:raise ValueError('unsupported wire')
        out.append((number,wire,value))
    return out

def get(items,number,wire):
    values=[value for field,kind,value in items if field==number and kind==wire]
    return values[-1] if values else None

def packed_varints(raw):
    output=[];value=shift=0
    for byte in raw:
        value|=(byte&127)<<shift
        if byte<128:output.append(value);value=shift=0
        else:
            shift+=7
            if shift>=70:raise ValueError('oversized packed integer')
    if shift:raise ValueError('truncated packed integer')
    return output

def step_time(connection,envelope):
    raw=get(envelope,2,2);uid=get(envelope,4,2)
    if not raw or not uid:return None
    indices=packed_varints(raw)
    if not indices:return None
    row=connection.execute('SELECT metadata FROM steps WHERE idx=?',(indices[0],)).fetchone()
    if not row or not row[0]:return None
    metadata=fields(row[0])
    if get(metadata,12,2)!=uid:return None
    stamp=get(metadata,1,2)
    return get(fields(stamp),1,0) if stamp else None

def generation(blob,connection=None):
    envelope=fields(blob);raw=get(envelope,1,2)
    if raw is None:return None
    chat=fields(raw);raw=get(chat,4,2)
    if raw is None:return None
    usage=fields(raw)
    # Field 3 already includes reasoning (9) and visible output (10).
    amount=sum(get(usage,n,0) or 0 for n in (2,3,4,5))
    if not amount:return None
    start=get(chat,9,2);stamp=get(fields(start),4,2) if start else None
    seconds=get(fields(stamp),1,0) if stamp else None
    if not seconds and connection is not None:seconds=step_time(connection,envelope)
    if not seconds or not 946684800 <= seconds <= 253402300799:
        raise ValueError('usage timestamp unavailable')
    label=get(chat,21,2) or get(chat,19,2)
    try:model=label.decode('utf-8').strip() if label else ''
    except UnicodeError:model=''
    if not model:
        enum=get(usage,1,0);model=f'反重力模型 #{enum}' if enum is not None else '反重力未标明模型'
    model=model[:120]
    response=get(usage,11,2)
    # Response IDs are scoped to a conversation and never exposed to the UI.
    return datetime.fromtimestamp(seconds).astimezone().date(),model,amount,response

class AntigravityReader:
    def __init__(self,home=None):
        self.home=Path(home) if home is not None else Path.home()/'.gemini'/'antigravity'
        self.cache={}
        self.last_active_ts=None

    def read(self,first_day):
        self.last_active_ts=None
        root=self.home/'conversations';daily=Counter();models=Counter()
        if not root.is_dir():return daily,models,False,'未找到反重力记录'
        errors=0
        try:paths=list(root.glob('*.db'))
        except OSError:return daily,models,False,'反重力记录目录无法读取'
        cutoff=datetime.combine(first_day,dt_time.min).astimezone().timestamp()
        active=set()
        for path in paths:
            try:
                stat=path.stat();wal=path.with_name(path.name+'-wal')
                ws=wal.stat() if wal.exists() else None
                latest_mtime=max(stat.st_mtime, ws.st_mtime if ws else 0)
                if latest_mtime < cutoff:
                    self.cache.pop(path, None)
                    continue
                if self.last_active_ts is None or latest_mtime > self.last_active_ts:
                    self.last_active_ts = latest_mtime
                active.add(path)
                signature=(stat.st_mtime_ns,stat.st_size,ws.st_mtime_ns if ws else 0,ws.st_size if ws else 0)
                cached=self.cache.get(path)
                if cached is None or cached[0]!=signature:
                    connection=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=1)
                    records={};missing=0
                    try:
                        for index,blob in connection.execute('SELECT idx,data FROM gen_metadata'):
                            try:
                                record=generation(blob,connection)
                                if record:
                                    day,model,amount,response=record
                                    key=response if response else ('row',index)
                                    if key not in records or amount>records[key][2]:records[key]=(day,model,amount)
                            except (ValueError,OverflowError,OSError,sqlite3.Error):missing+=1
                    finally:connection.close()
                    cached=(signature,list(records.values()),missing);self.cache[path]=cached
                errors+=cached[2]
                for day,model,amount in cached[1]:
                    if day>=first_day:daily[day]+=amount;models[(day,model)]+=amount
            except (OSError,sqlite3.Error,ValueError):errors+=1
        self.cache={path:entry for path,entry in self.cache.items() if path in active}
        return daily,models,True,(f'反重力有 {errors} 条记录或数据库未能归入统计' if errors else '')
