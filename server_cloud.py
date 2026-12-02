"""
YouVin Cloud Server v4.2 — Render.com
- /library, /delete, /rename, /reorder  — يقرأ/يعدّل R2
- /download  — يحمّل من YouTube على Render ويرفع إلى R2
- /job/<id>  — حالة التحميل
- الأغاني تُشغَّل مباشرة من R2
"""

import os, re, json, threading, uuid, time, tempfile, shutil, subprocess, sys
import boto3
from flask import Flask, request, jsonify
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── Make pip-installed tools (deno, yt-dlp) visible on PATH ──────────────────
os.environ['PATH'] = os.path.dirname(sys.executable) + os.pathsep + os.environ.get('PATH', '')

# ── Keep yt-dlp + JS challenge solver up to date on startup ──────────────────
try:
    subprocess.run(
        [sys.executable, '-m', 'pip', 'install', '-U', 'yt-dlp', 'yt-dlp-ejs', 'deno', '--quiet'],
        timeout=180
    )
    print('[YouVin] yt-dlp / yt-dlp-ejs / deno updated')
except Exception as e:
    print(f'[YouVin] update skipped: {e}')

# ── R2 Config ─────────────────────────────────────────────────────────────────
R2_ACCOUNT_ID = os.environ.get('R2_ACCOUNT_ID', '8143bcf45fca20e95fb4d43f3e46c474')
R2_ACCESS_KEY = os.environ.get('R2_ACCESS_KEY', '8f12f945a7283401f0718fe5108cca79')
R2_SECRET_KEY = os.environ.get('R2_SECRET_KEY', '385247751cb11de26bede82f3617143df89439d34df94b6a12553fa05794629a')
R2_BUCKET     = os.environ.get('R2_BUCKET', 'youvin-music')
R2_ENDPOINT   = f'https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com'
R2_PUBLIC_URL = f'https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com/{R2_BUCKET}'

API_KEY       = os.environ.get('API_KEY', 'youvin-secret-2024')

# ── S3 Client ─────────────────────────────────────────────────────────────────
s3 = boto3.client(
    's3',
    endpoint_url=R2_ENDPOINT,
    aws_access_key_id=R2_ACCESS_KEY,
    aws_secret_access_key=R2_SECRET_KEY,
    region_name='auto'
)

def song_url(key):
    """رابط موقّع صالح 7 أيام — يعمل حتى لو الـ bucket غير عام"""
    return s3.generate_presigned_url(
        'get_object',
        Params={'Bucket': R2_BUCKET, 'Key': key},
        ExpiresIn=604800
    )

# ── Premium: يقرره السيرفر فقط (Render → Environment → PREMIUM_IDS) ───────────
PREMIUM_IDS = {x.strip() for x in os.environ.get('PREMIUM_IDS', '').split(',') if x.strip()}

def user_sub(user):
    return 'lifetime' if user in PREMIUM_IDS else 'free'

app = Flask(__name__)
CORS(app)

jobs = {}  # job_id → {status, title, url, error}

# ── Auth ──────────────────────────────────────────────────────────────────────
def auth_ok():
    return (request.headers.get('X-API-Key') == API_KEY or
            request.args.get('key') == API_KEY)

# ── Content type helper ───────────────────────────────────────────────────────
def get_content_type(filename):
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'mp3'
    types = {
        'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'flac': 'audio/flac',
        'wav': 'audio/wav', 'ogg': 'audio/ogg', 'mp4': 'video/mp4',
        'mov': 'video/quicktime', 'mkv': 'video/x-matroska',
        'webm': 'video/webm', 'avi': 'video/avi'
    }
    return types.get(ext, 'audio/mpeg')

# ── Storage size for user ─────────────────────────────────────────────────────
def get_user_storage(user):
    try:
        resp = s3.list_objects_v2(Bucket=R2_BUCKET, Prefix=f'songs/{user}/')
        return sum(o['Size'] for o in resp.get('Contents', []))
    except:
        return 0

# ── YouTube download (yt-dlp) ─────────────────────────────────────────────────
def build_ydl_opts(fmt, quality, out_dir, mode):
    """
    mode 'mobile'  : android/ios clients, بدون cookies (تعمل غالباً مع السيرفرات)
    mode 'cookies' : web clients مع youtube_cookies.txt (احتياطي)
    """
    opts = {
        'outtmpl': os.path.join(out_dir, '%(title)s.%(ext)s'),
        'noplaylist': True,
        'quiet': True,
        'retries': 10,
        'fragment_retries': 10,
        'socket_timeout': 30,
    }

    if fmt == 'mp4':
        opts['format'] = 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best'
        opts['merge_output_format'] = 'mp4'
    else:
        audio_fmt = {'mp3': 'mp3', 'm4a': 'm4a', 'flac': 'flac'}.get(fmt, 'mp3')
        opts['format'] = 'bestaudio/best'
        opts['postprocessors'] = [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': audio_fmt,
            'preferredquality': '0',
        }]

    if mode == 'mobile':
        opts['extractor_args'] = {'youtube': {'player_client': ['android', 'ios']}}
    else:
        cookies_path = os.environ.get('COOKIES_FILE', os.path.join(BASE_DIR, 'youtube_cookies.txt'))
        if not os.path.exists(cookies_path):
            raise Exception('no cookies file')
        opts['cookiefile'] = cookies_path
        opts['extractor_args'] = {'youtube': {'player_client': ['web_safari', 'web']}}

    return opts

def run_yt_dlp(url, fmt, quality, base_tmp):
    """يجرّب الأوضاع بالترتيب ويعيد (title, local_file) عند النجاح."""
    import yt_dlp

    cookies_path = os.environ.get('COOKIES_FILE', os.path.join(BASE_DIR, 'youtube_cookies.txt'))
    modes = ['mobile']
    if os.path.exists(cookies_path):
        modes.append('cookies')

    errors = []
    for mode in modes:
        attempt_dir = tempfile.mkdtemp(prefix=f'{mode}_', dir=base_tmp)
        try:
            opts = build_ydl_opts(fmt, quality, attempt_dir, mode)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = info.get('title', 'Unknown')

            candidates = [
                os.path.join(attempt_dir, f) for f in os.listdir(attempt_dir)
                if not f.endswith(('.part', '.ytdl', '.temp'))
            ]
            if candidates:
                local_file = max(candidates, key=os.path.getsize)
                return title, local_file
            errors.append(f'{mode}: no file produced')
        except Exception as e:
            errors.append(f'{mode}: {e}')

    raise Exception(' | '.join(errors) or 'download failed')

# ── Download from YouTube ─────────────────────────────────────────────────────
@app.route('/download', methods=['POST'])
def download():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401

    data    = request.get_json(force=True)
    url     = data.get('url', '').strip()
    user    = data.get('user', 'unknown')
    fmt     = data.get('format', 'mp3')
    quality = data.get('quality', '320')
    sub     = user_sub(user)

    if not url:
        return jsonify({'error': 'no url'}), 400

    # Storage limit check (100 MB free)
    used = get_user_storage(user)
    if sub == 'free' and used >= 100 * 1024 * 1024:
        return jsonify({'error': 'storage_full'}), 400

    job_id = str(uuid.uuid4())
    jobs[job_id] = {'status': 'pending', 'title': None, 'url': None, 'error': None}

    def do_download():
        base_tmp = tempfile.mkdtemp(prefix=f'youvin_{job_id}_')
        try:
            jobs[job_id]['status'] = 'downloading'
            title, local_file = run_yt_dlp(url, fmt, quality, base_tmp)

            filename = os.path.basename(local_file)
            safe     = re.sub(r'[^\w\-. ]', '_', filename)
            r2_key   = f'songs/{user}/{safe}'
            ct       = get_content_type(safe)

            jobs[job_id]['status'] = 'uploading'
            s3.upload_file(local_file, R2_BUCKET, r2_key, ExtraArgs={'ContentType': ct})

            r2_url = song_url(r2_key)
            jobs[job_id].update({'status': 'done', 'title': title, 'url': r2_url, 'filename': safe})

        except Exception as e:
            jobs[job_id].update({'status': 'error', 'error': str(e)})
        finally:
            shutil.rmtree(base_tmp, ignore_errors=True)

    threading.Thread(target=do_download, daemon=True).start()
    return jsonify({'job_id': job_id})

# ── Upload file directly (from device) ───────────────────────────────────────
def media_ok(path):
    """يتحقق أن الملف صوت/فيديو قابل للتشغيل عبر ffprobe. إن لم يكن ffprobe متوفراً لا نرفض."""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=60
        )
        if r.returncode != 0:
            return False
        return float(r.stdout.strip() or 0) > 0
    except FileNotFoundError:
        return True
    except Exception:
        return False

@app.route('/upload', methods=['POST'])
def upload():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    user = request.form.get('user', 'unknown')
    sub  = user_sub(user)
    f    = request.files.get('file')
    if not f:
        return jsonify({'error': 'no file'}), 400

    used = get_user_storage(user)
    if sub == 'free' and used >= 100 * 1024 * 1024:
        return jsonify({'error': 'storage_full'}), 400

    filename = re.sub(r'[^\w\-. ]', '_', f.filename or f'upload_{int(time.time())}.mp3')
    r2_key   = f'songs/{user}/{filename}'
    ct       = get_content_type(filename)

    tmp_dir  = tempfile.mkdtemp(prefix='up_')
    tmp_path = os.path.join(tmp_dir, filename)
    try:
        f.save(tmp_path)
        if os.path.getsize(tmp_path) == 0:
            return jsonify({'error': 'empty_file'}), 400
        if not media_ok(tmp_path):
            return jsonify({'error': 'invalid_media'}), 400
        s3.upload_file(tmp_path, R2_BUCKET, r2_key, ExtraArgs={'ContentType': ct})
        url = song_url(r2_key)
        title = filename.rsplit('.', 1)[0].replace('_', ' ')
        return jsonify({'ok': True, 'url': url, 'filename': filename, 'title': title})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

# ── Convert a saved video to MP3 (own library files only) ──────────────────────
VIDEO_EXTS = {'mp4', 'm4v', 'mov', 'mkv', 'webm', 'avi'}

def ffmpeg_bin():
    # uses the ffmpeg bundled by imageio-ffmpeg if installed, otherwise the system ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return 'ffmpeg'

@app.route('/convert', methods=['POST'])
def convert_to_mp3():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    data = request.get_json(force=True) or {}
    user = data.get('user', '')
    name = data.get('filename', '')
    ext  = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
    if not user or not name or ext not in VIDEO_EXTS:
        return jsonify({'error': 'not a video file'}), 400
    # conversion can take minutes: run it in the background and let the app poll /job/<id>
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {'status': 'converting', 'title': None, 'filename': None, 'error': None}
    threading.Thread(target=do_convert, args=(job_id, user, name, ext), daemon=True).start()
    return jsonify({'job_id': job_id})

def do_convert(job_id, user, name, ext):
    base     = re.sub(r'[^\w\-. ]', '_', name.rsplit('.', 1)[0])
    new_name = base + '.mp3'
    src_key  = f'songs/{user}/{name}'
    dst_key  = f'songs/{user}/{new_name}'
    tmp_dir  = tempfile.mkdtemp(prefix='conv_')
    in_path  = os.path.join(tmp_dir, 'in.' + ext)
    out_path = os.path.join(tmp_dir, 'out.mp3')
    try:
        if dst_key != src_key:
            try:
                s3.head_object(Bucket=R2_BUCKET, Key=dst_key)
                # a file with this name already exists: make the new name unique
                new_name = f'{base}_{uuid.uuid4().hex[:6]}.mp3'
                dst_key  = f'songs/{user}/{new_name}'
            except Exception:
                pass
        s3.download_file(R2_BUCKET, src_key, in_path)
        proc = subprocess.run(
            [ffmpeg_bin(), '-y', '-i', in_path, '-vn', '-acodec', 'libmp3lame', '-q:a', '2', out_path],
            capture_output=True, timeout=900)
        if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
            raise Exception('conversion failed')
        if not media_ok(out_path):
            raise Exception('invalid_media')
        s3.upload_file(out_path, R2_BUCKET, dst_key, ExtraArgs={'ContentType': 'audio/mpeg'})
        s3.delete_object(Bucket=R2_BUCKET, Key=src_key)
        jobs[job_id].update({'status': 'done', 'filename': new_name, 'title': base.replace('_', ' ')})
    except Exception as e:
        jobs[job_id].update({'status': 'error', 'error': str(e)})
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

# ── Job status ────────────────────────────────────────────────────────────────
@app.route('/job/<job_id>')
def job_status(job_id):
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    j = jobs.get(job_id)
    if not j:
        return jsonify({'error': 'not found'}), 404
    return jsonify(j)

# ── Library: list user's songs from R2 ───────────────────────────────────────
@app.route('/library')
def library():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401

    user = request.args.get('user', '')
    if not user:
        return jsonify({'error': 'no user'}), 400

    try:
        resp    = s3.list_objects_v2(Bucket=R2_BUCKET, Prefix=f'songs/{user}/')
        objects = resp.get('Contents', [])

        songs       = []
        total_bytes = 0
        for obj in objects:
            key      = obj['Key']
            filename = key.split('/')[-1]
            if not filename:
                continue
            size = obj['Size']
            total_bytes += size
            ext   = filename.rsplit('.', 1)[-1].lower() if '.' in filename else 'mp3'
            title = filename.rsplit('.', 1)[0].replace('_', ' ')
            url   = song_url(key)
            songs.append({'filename': filename, 'title': title, 'url': url, 'size': size, 'ext': ext})

        songs.sort(key=lambda s: s['filename'])

        # Apply saved order
        try:
            obj   = s3.get_object(Bucket=R2_BUCKET, Key=f'meta/{user}/order.json')
            order = json.loads(obj['Body'].read())
            order_map = {fn: i for i, fn in enumerate(order)}
            songs.sort(key=lambda s: order_map.get(s['filename'], 9999))
        except:
            pass

        limit_bytes = 100 * 1024 * 1024
        storage = {
            'used':    total_bytes,
            'limit':   limit_bytes,
            'percent': round(total_bytes / limit_bytes * 100, 1) if limit_bytes > 0 else 0
        }

        return jsonify({'songs': songs, 'storage': storage, 'subType': user_sub(user)})

    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── Delete song from R2 ───────────────────────────────────────────────────────
@app.route('/delete/<user>/<filename>', methods=['DELETE'])
def delete_song(user, filename):
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    try:
        s3.delete_object(Bucket=R2_BUCKET, Key=f'songs/{user}/{filename}')
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── Rename ────────────────────────────────────────────────────────────────────
@app.route('/rename', methods=['POST'])
def rename():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    data      = request.get_json(force=True)
    user      = data.get('user', '')
    old_name  = data.get('old', '')
    new_title = data.get('new', '').strip()
    if not user or not old_name or not new_title:
        return jsonify({'error': 'missing fields'}), 400
    ext      = old_name.rsplit('.', 1)[-1] if '.' in old_name else 'mp3'
    new_safe = re.sub(r'[^\w\-. ]', '_', new_title) + '.' + ext
    old_key  = f'songs/{user}/{old_name}'
    new_key  = f'songs/{user}/{new_safe}'
    try:
        s3.copy_object(Bucket=R2_BUCKET, CopySource={'Bucket': R2_BUCKET, 'Key': old_key}, Key=new_key)
        s3.delete_object(Bucket=R2_BUCKET, Key=old_key)
        return jsonify({'ok': True, 'filename': new_safe, 'url': song_url(new_key)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── Reorder ───────────────────────────────────────────────────────────────────
@app.route('/reorder', methods=['POST'])
def reorder():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    data  = request.get_json(force=True)
    user  = data.get('user', '')
    order = data.get('order', [])
    if not user:
        return jsonify({'error': 'no user'}), 400
    try:
        s3.put_object(
            Bucket=R2_BUCKET, Key=f'meta/{user}/order.json',
            Body=json.dumps(order).encode(), ContentType='application/json'
        )
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── YouTube search (uses the official YouTube Data API v3) ───────────────────
YOUTUBE_API_KEY = os.environ.get('YOUTUBE_API_KEY', '')

def guess_search_language(q):
    """Rough language hint for YouTube's relevanceLanguage from the characters in the query."""
    kurdish_arabic = set('ڵێۆڕەڤگپچژۊ')          # letters that mainly appear in Kurdish (Sorani)
    kurdish_latin = set('êîûşçÊÎÛŞÇ')            # letters that mainly appear in Kurdish (Kurmanji)
    if any(c in kurdish_arabic for c in q) or any(c in kurdish_latin for c in q):
        return 'ku'
    if any('\u0600' <= c <= '\u06FF' for c in q):
        return 'ar'
    return ''

@app.route('/yt/search')
def yt_search():
    if not auth_ok():
        return jsonify({'error': 'unauthorized'}), 401
    q = (request.args.get('q') or '').strip()
    page = (request.args.get('page') or '').strip()
    if not q or len(q) > 100:
        return jsonify({'items': [], 'next': ''})
    if not YOUTUBE_API_KEY:
        return jsonify({'error': 'YOUTUBE_API_KEY not set'}), 500
    try:
        from urllib.parse import urlencode
        from urllib.request import urlopen
        params = {
            'part': 'snippet', 'type': 'video', 'maxResults': 25,
            'q': q, 'safeSearch': 'moderate', 'key': YOUTUBE_API_KEY,
        }
        if page:
            params['pageToken'] = page
        lang = guess_search_language(q)
        data = None
        if lang:
            # hint YouTube about the language of the query; if the hint is refused, search without it
            try:
                url = 'https://www.googleapis.com/youtube/v3/search?' + urlencode(dict(params, relevanceLanguage=lang))
                with urlopen(url, timeout=15) as r:
                    data = json.loads(r.read().decode('utf-8'))
            except Exception:
                data = None
        if data is None:
            url = 'https://www.googleapis.com/youtube/v3/search?' + urlencode(params)
            with urlopen(url, timeout=15) as r:
                data = json.loads(r.read().decode('utf-8'))
    except Exception:
        return jsonify({'error': 'youtube request failed'}), 502
    out = []
    for it in data.get('items', []):
        vid = (it.get('id') or {}).get('videoId')
        sn = it.get('snippet') or {}
        if not vid:
            continue
        thumbs = sn.get('thumbnails') or {}
        thumb = (thumbs.get('medium') or thumbs.get('default') or {}).get('url', '')
        out.append({'id': vid, 'title': sn.get('title', ''), 'channel': sn.get('channelTitle', ''), 'thumb': thumb})
    return jsonify({'items': out, 'next': data.get('nextPageToken', '')})

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'YouVin Cloud v4.4 (Render) — port {port}')
    app.run(host='0.0.0.0', port=port, debug=False)
