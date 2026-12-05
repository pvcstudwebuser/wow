import os, re, json, uuid, sqlite3, mimetypes, subprocess, tempfile
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse
from mutagen import File as MutagenFile

DATA_DIR = Path(os.getenv('DATA_DIR', '/data'))
AUDIO_DIR = DATA_DIR / 'audio'
CACHE_DIR = DATA_DIR / 'cache'
DB_PATH = DATA_DIR / 'library.sqlite3'
API_TOKEN = os.getenv('API_TOKEN', '')
MAX_UPLOAD_MB = int(os.getenv('MAX_UPLOAD_MB', '500'))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_EXTS = {'.mp3', '.m4a', '.aac', '.flac', '.wav', '.ogg', '.opus', '.aiff', '.aif', '.alac'}
LOSSLESS_CODECS = {'flac', 'alac', 'wavpack', 'ape', 'pcm_s16le', 'pcm_s24le', 'pcm_s32le', 'pcm_f32le', 'pcm_f64le'}
QUALITY = {
    'alac_hires': {'codec':'alac', 'mime':'audio/mp4', 'ext':'.m4a', 'label':'ALAC Hi-Res', 'lossless':True},
    'alac_lossless': {'codec':'alac', 'mime':'audio/mp4', 'ext':'.m4a', 'label':'ALAC Lossless', 'lossless':True},
    'flac': {'codec':'flac', 'mime':'audio/flac', 'ext':'.flac', 'label':'FLAC Lossless', 'lossless':True},
    'aac_320': {'codec':'aac', 'bitrate':320000, 'mime':'audio/mp4', 'ext':'.m4a', 'label':'AAC 320 kbps'},
    'aac_256': {'codec':'aac', 'bitrate':256000, 'mime':'audio/mp4', 'ext':'.m4a', 'label':'AAC 256 kbps'},
    'aac_128': {'codec':'aac', 'bitrate':128000, 'mime':'audio/mp4', 'ext':'.m4a', 'label':'AAC 128 kbps'},
    'aac_96': {'codec':'aac', 'bitrate':96000, 'mime':'audio/mp4', 'ext':'.m4a', 'label':'AAC 96 kbps'},
}

app = FastAPI(title='ArchiveTune Personal Audio Library', version='1.0.0', description='Private, self-hosted library for audio files you own or are authorized to use.')

for p in (DATA_DIR, AUDIO_DIR, CACHE_DIR): p.mkdir(parents=True, exist_ok=True)

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

with db() as con:
    con.execute('''CREATE TABLE IF NOT EXISTS tracks (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT,
        duration REAL, path TEXT NOT NULL, original_name TEXT, codec TEXT,
        sample_rate INTEGER, bitrate INTEGER, channels INTEGER, lossless INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)''')


def auth(authorization: Optional[str] = Header(default=None)):
    if not API_TOKEN:
        raise HTTPException(503, 'Server is not configured: API_TOKEN is missing')
    expected = 'Bearer ' + API_TOKEN
    if not authorization or not __safe_equal(authorization, expected):
        raise HTTPException(401, 'Invalid or missing API token')
    return True

def __safe_equal(a, b):
    import hmac
    return hmac.compare_digest(str(a), str(b))

def ffprobe(path: Path):
    try:
        raw = subprocess.check_output(['ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=codec_name,sample_rate,bit_rate,channels,bits_per_sample,bits_per_raw_sample','-of','json',str(path)], stderr=subprocess.STDOUT, timeout=20)
        streams = json.loads(raw).get('streams', [])
        return streams[0] if streams else {}
    except Exception:
        return {}

def read_tags(path: Path):
    audio = MutagenFile(path, easy=True)
    tags = audio.tags if audio else {}
    def first(*keys):
        for k in keys:
            try:
                v = tags.get(k) if tags else None
            except Exception:
                v = None
            if v:
                return str(v[0] if isinstance(v, (list, tuple)) else v).strip()
        return ''
    duration = float(audio.info.length) if audio and getattr(audio, 'info', None) and getattr(audio.info, 'length', None) else None
    return first('title','©nam'), first('artist','©ART','albumartist'), first('album','©alb'), duration

def codec_is_lossless(codec):
    c = (codec or '').lower()
    return c in LOSSLESS_CODECS or c.startswith('pcm_')

def get_track(track_id):
    with db() as con:
        row = con.execute('SELECT * FROM tracks WHERE id=?', (track_id,)).fetchone()
    if not row: raise HTTPException(404, 'Track not found')
    return dict(row)

def quality_info(track, quality):
    if quality not in QUALITY: raise HTTPException(400, 'Unknown audio quality')
    q = QUALITY[quality]
    lossless = bool(track['lossless'])
    source_bitrate = int(track['bitrate'] or 0)
    source_rate = int(track['sample_rate'] or 0)
    if q.get('lossless') and not lossless:
        raise HTTPException(409, 'This upload is lossy. A lossless ALAC/FLAC version cannot be created from it.')
    if quality == 'alac_hires' and source_rate <= 48000:
        raise HTTPException(409, 'This upload is not high-resolution audio; Hi-Res ALAC is unavailable.')
    if q['codec'] == 'aac' and not lossless and source_bitrate <= 0:
        raise HTTPException(409, 'The source bitrate is unknown, so the service will not claim a higher AAC quality.')
    if q['codec'] == 'aac' and not lossless and source_bitrate < q['bitrate']:
        raise HTTPException(409, f"This source is only {source_bitrate // 1000} kbps; AAC {q['bitrate']//1000} kbps would only upsample it. Choose a lower AAC option.")
    return q

def variant_path(track, quality):
    q = quality_info(track, quality)
    source = Path(track['path'])
    if not source.exists(): raise HTTPException(404, 'Audio file is missing from storage')
    source_codec = (track['codec'] or '').lower()
    source_ext = source.suffix.lower()
    if quality == 'alac_hires' or quality == 'alac_lossless' or quality == 'flac' or q['codec'] == 'aac':
        target = CACHE_DIR / f"{track['id']}-{quality}{q['ext']}"
        if target.exists() and target.stat().st_size > 0: return target
        temp = target.with_name(target.stem + '.tmp' + target.suffix)
        cmd = ['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-i',str(source),'-map','0:a:0','-map_metadata','0','-vn']
        if q['codec'] == 'alac': cmd += ['-c:a','alac']
        elif q['codec'] == 'flac': cmd += ['-c:a','flac']
        else: cmd += ['-c:a','aac','-b:a',str(q['bitrate'])]
        cmd += [str(temp)]
        try:
            subprocess.run(cmd, check=True, timeout=900, capture_output=True)
            temp.replace(target)
        except subprocess.TimeoutExpired:
            temp.unlink(missing_ok=True); raise HTTPException(504, 'Audio conversion timed out')
        except subprocess.CalledProcessError as e:
            temp.unlink(missing_ok=True); raise HTTPException(500, 'Audio conversion failed: ' + e.stderr.decode('utf-8','ignore')[-500:])
        return target
    return source

@app.get('/')
def root():
    return {'service':'ArchiveTune Personal Audio Library','status':'ok','docs':'/docs','health':'/health'}

@app.get('/health')
def health():
    return {'status':'ok','ffmpeg':subprocess.call(['ffmpeg','-version'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)==0,'storage':str(DATA_DIR)}

@app.get('/api/search')
def search(q: str, limit: int = 10, _=Depends(auth)):
    q = q.strip().lower()
    if not q: return {'tracks':[]}
    limit = max(1, min(limit, 100))
    with db() as con:
        rows = con.execute('SELECT * FROM tracks').fetchall()
    terms = [x for x in re.split(r'\s+', q) if x]
    scored = []
    for row in rows:
        d = dict(row); hay = (d['title']+' '+d['artist']+' '+(d['album'] or '')).lower()
        score = sum(3 if t in d['title'].lower() else 2 if t in d['artist'].lower() else 1 if t in hay else 0 for t in terms)
        if score:
            scored.append((score, d))
    scored.sort(key=lambda x:(-x[0], x[1]['title'].lower()))
    out=[]
    for _,t in scored[:limit]:
        out.append({'id':t['id'],'title':t['title'],'artists':[t['artist']],'album':t['album'] or '', 'duration':t['duration'], 'durationMs':int(t['duration']*1000) if t['duration'] else None})
    return {'tracks':out}

@app.post('/api/tracks', status_code=201)
async def upload_track(file: UploadFile = File(...), title: str = Form(''), artist: str = Form(''), album: str = Form(''), _=Depends(auth)):
    ext = Path(file.filename or '').suffix.lower()
    if ext not in ALLOWED_EXTS: raise HTTPException(415, 'Unsupported audio extension')
    track_id = uuid.uuid4().hex
    target = AUDIO_DIR / f'{track_id}{ext}'
    size=0
    try:
        with target.open('wb') as out:
            while True:
                chunk = await file.read(1024*1024)
                if not chunk: break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES: raise HTTPException(413, f'File exceeds {MAX_UPLOAD_MB} MB limit')
                out.write(chunk)
    except Exception:
        target.unlink(missing_ok=True); raise
    if not size: target.unlink(missing_ok=True); raise HTTPException(400, 'Empty upload')
    tag_title, tag_artist, tag_album, duration = read_tags(target)
    probe = ffprobe(target)
    codec = str(probe.get('codec_name') or ext.lstrip('.')).lower()
    sample_rate = int(probe.get('sample_rate') or 0)
    bitrate = int(probe.get('bit_rate') or 0)
    channels = int(probe.get('channels') or 0)
    lossless = codec_is_lossless(codec)
    title = (title or tag_title or Path(file.filename).stem).strip()
    artist = (artist or tag_artist or 'Unknown Artist').strip()
    album = (album or tag_album).strip()
    with db() as con:
        con.execute('INSERT INTO tracks(id,title,artist,album,duration,path,original_name,codec,sample_rate,bitrate,channels,lossless) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (track_id,title,artist,album or None,duration,str(target),file.filename,codec,sample_rate,bitrate,channels,1 if lossless else 0))
    return {'id':track_id,'title':title,'artist':artist,'album':album,'codec':codec,'sampleRate':sample_rate,'bitrate':bitrate,'channels':channels,'lossless':lossless,'availableQualities':available_qualities({'lossless':lossless,'sample_rate':sample_rate,'bitrate':bitrate})}

def available_qualities(track):
    result=[]
    for key,q in QUALITY.items():
        try: quality_info(track,key); result.append(key)
        except HTTPException: pass
    return result

@app.get('/api/tracks')
def list_tracks(limit: int = 100, _=Depends(auth)):
    with db() as con: rows=con.execute('SELECT * FROM tracks ORDER BY created_at DESC LIMIT ?', (max(1,min(limit,500)),)).fetchall()
    return {'tracks':[{'id':r['id'],'title':r['title'],'artist':r['artist'],'album':r['album'],'codec':r['codec'],'sampleRate':r['sample_rate'],'bitrate':r['bitrate'],'lossless':bool(r['lossless'])} for r in rows]}

@app.get('/api/resolve/{track_id}')
def resolve(track_id: str, quality: str = 'alac_lossless', _=Depends(auth)):
    t=get_track(track_id); q=quality_info(t,quality)
    # Conversion is deferred to the media request, keeping ArchiveTune's 15-second resolver budget safe.
    return {'url':f"/api/stream/{track_id}?quality={quality}",'mimeType':q['mime'],'codecs':q['codec'],'bitrate':q.get('bitrate',0) or int(t['bitrate'] or 0),'sampleRate':int(t['sample_rate'] or 0),'contentLength':0,'expiresInSeconds':3600,'variant':f"{track_id}-{quality}",'provider':'Personal uploaded audio library'}

@app.get('/api/stream/{track_id}')
def stream(track_id: str, request: Request, quality: str = 'alac_lossless', _=Depends(auth)):
    t=get_track(track_id); q=quality_info(t,quality); path=variant_path(t,quality)
    size=path.stat().st_size
    range_header=request.headers.get('range')
    start,end=0,size-1
    status=200
    headers={'Accept-Ranges':'bytes','Content-Length':str(size),'Content-Type':q['mime'],'Cache-Control':'private, max-age=3600'}
    if range_header:
        m=re.match(r'bytes=(\d*)-(\d*)$',range_header.strip())
        if not m: raise HTTPException(416,'Invalid byte range',headers={'Content-Range':f'bytes */{size}'})
        if m.group(1): start=int(m.group(1))
        if m.group(2): end=int(m.group(2))
        if not m.group(1) and m.group(2): start=max(0,size-int(m.group(2))); end=size-1
        if start > end or start >= size: raise HTTPException(416,'Range not satisfiable',headers={'Content-Range':f'bytes */{size}'})
        end=min(end,size-1); status=206
        headers['Content-Range']=f'bytes {start}-{end}/{size}'; headers['Content-Length']=str(end-start+1)
    def chunks():
        with path.open('rb') as f:
            f.seek(start); remaining=end-start+1
            while remaining:
                chunk=f.read(min(1024*1024,remaining))
                if not chunk: break
                remaining-=len(chunk); yield chunk
    return StreamingResponse(chunks(),status_code=status,headers=headers,media_type=q['mime'])

@app.delete('/api/tracks/{track_id}')
def delete_track(track_id: str, _=Depends(auth)):
    t=get_track(track_id)
    Path(t['path']).unlink(missing_ok=True)
    for p in CACHE_DIR.glob(track_id+'-*'): p.unlink(missing_ok=True)
    with db() as con: con.execute('DELETE FROM tracks WHERE id=?',(track_id,))
    return {'deleted':track_id}

@app.get('/upload', response_class=HTMLResponse)
def upload_page():
    return '''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Personal Audio Library</title><style>body{font:16px system-ui;max-width:680px;margin:40px auto;padding:0 18px;background:#10141d;color:#eef2ff}input,button{font:inherit;padding:12px;margin:6px 0;width:100%;box-sizing:border-box;border-radius:8px;border:1px solid #48536b;background:#1d2635;color:white}button{background:#2563eb;border:0;font-weight:700}small{color:#aab4c8}</style></head><body><h1>Personal Audio Library</h1><p>Upload audio files you own or are authorized to store. Enter your API token; it is sent only to this server.</p><form id="f"><input id="token" type="password" placeholder="API token" required><input id="file" type="file" accept="audio/*,.flac,.alac" required><input id="title" placeholder="Title (optional)"><input id="artist" placeholder="Artist (optional)"><input id="album" placeholder="Album (optional)"><button>Upload audio</button></form><pre id="out"></pre><script>document.getElementById('f').onsubmit=async e=>{e.preventDefault();let b=new FormData();b.append('file',document.getElementById('file').files[0]);for(let k of ['title','artist','album'])b.append(k,document.getElementById(k).value);let o=document.getElementById('out');o.textContent='Uploading…';try{let r=await fetch('/api/tracks',{method:'POST',headers:{Authorization:'Bearer '+document.getElementById('token').value},body:b});let t=await r.text();o.textContent=r.status+' '+t}catch(x){o.textContent=String(x)}};</script></body></html>'''
