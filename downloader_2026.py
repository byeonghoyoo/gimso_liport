# -*- coding: utf-8 -*-
"""뷰티블라썸 다운로더 (2026 수정판) — local video/audio downloader with clipping & upscaling.

원본(downloader_ig.py) 대비 수정 내용:
  1. yt-dlp 버전 점검 + 낡으면 UI에 경고 배너
  2. 유튜브 봇차단 우회: player_client 다중 폴백 (tv / web_safari / android)
  3. 결과 파일 선택 버그 수정: info['requested_downloads']로 실제 경로 사용
     (기존 os.listdir()[0] 방식은 롱폼 병합 시 조각 파일을 집는 버그)
  4. 실제 에러 메시지 노출 (quiet/no_warnings 로 삼켜지던 원인 표시)
  5. 재시도/타임아웃/동시 조각 다운로드 추가 (롱폼 안정성·속도)
  6. 병합 실패 시 단일 파일 포맷으로 자동 폴백
  7. 틱톡/인스타: 쿠키 자동 탐색 + 사이트별 cookies 파일 지원

Run:  python downloader_2026.py   ->   http://127.0.0.1:5000
"""

import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
import webbrowser

from flask import Flask, request, jsonify, send_file, render_template_string
import yt_dlp

APP_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(APP_DIR, 'out')
os.makedirs(OUT_DIR, exist_ok=True)

RE_MODEL = 'realesrgan-x4plus'
RE_SCALE = 2

# 이 날짜보다 오래된 yt-dlp면 UI에 업데이트 경고를 띄운다.
MIN_YTDLP = '2026.08.01'

_NO_WINDOW = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}


def _ytdlp_version():
    try:
        return yt_dlp.version.__version__
    except Exception:
        return '0'


def _ytdlp_stale():
    """yt-dlp 버전이 MIN_YTDLP보다 오래됐는지. 유튜브/틱톡/인스타 실패의 최대 원인."""
    def key(v):
        return [int(x) for x in re.findall(r'\d+', v)[:3]] or [0]
    try:
        return key(_ytdlp_version()) < key(MIN_YTDLP)
    except Exception:
        return False


def _which(*names, subdir=None):
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    base = os.path.join(APP_DIR, subdir) if subdir else APP_DIR
    for n in names:
        cand = os.path.join(base, n if (n.endswith('.exe') or sys.platform != 'win32') else n + '.exe')
        if os.path.exists(cand):
            return cand
    return None


def _ffmpeg():
    exe = 'ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg'
    for base in (getattr(sys, '_MEIPASS', ''), APP_DIR, os.path.join(APP_DIR, 'vendor')):
        cand = os.path.join(base, exe) if base else ''
        if cand and os.path.exists(cand):
            return cand
    p = _which('ffmpeg')
    if p:
        return p
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _ffmpeg_for_ytdlp():
    """yt-dlp 에 넘길 수 있는 ffmpeg 경로.

    [버그 수정 — 롱폼 실패의 실제 원인]
    imageio-ffmpeg 가 주는 실행파일 이름은 'ffmpeg-win-x86_64-v7.0.2.exe' 처럼
    'ffmpeg' 가 아니다. yt-dlp 는 ffmpeg_location 의 파일 이름이 ffmpeg/avconv 가
    아니면 그냥 무시해 버린다 → "ffmpeg is not installed" → 병합 실패.
    롱폼은 video+audio 를 따로 받아 병합해야 하므로 여기서 전부 터졌다.
    (숏폼은 단일 파일이라 병합이 없어서 통과했다.)

    해결: 올바른 이름('ffmpeg' / 'ffmpeg.exe')으로 vendor 폴더에 복사한 뒤
    그 '디렉터리'를 yt-dlp 에 알려준다.
    """
    src = _ffmpeg()
    if not src:
        return None
    want = 'ffmpeg.exe' if sys.platform == 'win32' else 'ffmpeg'
    if os.path.basename(src) == want:
        return src
    vendor = os.path.join(APP_DIR, 'vendor')
    os.makedirs(vendor, exist_ok=True)
    dst = os.path.join(vendor, want)
    try:
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copy2(src, dst)
            if sys.platform != 'win32':
                os.chmod(dst, 0o755)
        return dst
    except Exception:
        return src


def _realesrgan():
    return _which('realesrgan-ncnn-vulkan', subdir='vendor') or _which('realesrgan-ncnn-vulkan')


def _run(cmd):
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_NO_WINDOW)


# [버그 수정] PATH 에는 '올바른 이름(ffmpeg)'이 있는 폴더를 넣어야 한다.
# yt-dlp 의 구간 자르기(부분 다운로드)는 ffmpeg_location 을 무시하고 PATH 만 보기 때문:
#   FFmpegFD.available() -> FFmpegPostProcessor()  (downloader 없이 생성 = 옵션 무시)
# 원본은 imageio 바이너리 폴더를 넣었는데 파일명이 'ffmpeg-win-x86_64-...' 라서
# which('ffmpeg') 가 실패했고 → "ffmpeg is not installed" → 구간 자르기/병합 실패.
_FF = _ffmpeg_for_ytdlp()
if _FF:
    os.environ['PATH'] = os.path.dirname(_FF) + os.pathsep + os.environ.get('PATH', '')


def _parse_time(s):
    """'90' -> 90, '1:30' -> 90, '1:02:03' -> 3723 ; '' -> None ; bad -> None."""
    s = (s or '').strip()
    if not s:
        return None
    try:
        parts = [float(p) for p in s.split(':')]
        sec = 0.0
        for p in parts:
            sec = sec * 60 + p
        return sec
    except ValueError:
        return None


app = Flask(__name__)
_tasks = {}


def _enhance_ffmpeg(src, tid):
    ff = _ffmpeg() or 'ffmpeg'
    out = os.path.join(OUT_DIR, f'{tid}_hd.mp4')
    _run([ff, '-y', '-i', src,
          '-vf', 'scale=iw*2:ih*2:flags=lanczos,unsharp=5:5:0.8:3:3:0.4',
          '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p',
          '-c:a', 'copy', out])
    return out


def _enhance_realesrgan(src, tid, fps):
    re_bin = _realesrgan()
    if not re_bin:
        raise RuntimeError('Real-ESRGAN 바이너리가 없습니다. realesrgan-ncnn-vulkan 를 ./vendor 에 넣어주세요.')
    ff = _ffmpeg() or 'ffmpeg'
    work = os.path.join(OUT_DIR, f'{tid}_frames')
    up = os.path.join(OUT_DIR, f'{tid}_frames_up')
    os.makedirs(work, exist_ok=True)
    os.makedirs(up, exist_ok=True)
    out = os.path.join(OUT_DIR, f'{tid}_sr.mp4')
    try:
        _run([ff, '-y', '-i', src, os.path.join(work, '%08d.png')])
        _run([re_bin, '-i', work, '-o', up, '-s', str(RE_SCALE), '-n', RE_MODEL])
        _run([ff, '-y', '-framerate', str(fps or 30),
              '-i', os.path.join(up, '%08d.png'), '-i', src,
              '-map', '0:v', '-map', '1:a?',
              '-c:v', 'libx264', '-crf', '18', '-pix_fmt', 'yuv420p',
              '-c:a', 'aac', '-shortest', out])
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(up, ignore_errors=True)


def _cookie_opts(url=''):
    """인스타/틱톡 등 로그인 필요한 사이트용 인증 옵션.

    우선순위:
      (1) 사이트별 쿠키:  cookies_instagram.txt / cookies_tiktok.txt / cookies_youtube.txt
      (2) 공용 쿠키:      cookies.txt  (앱 폴더 또는 out 폴더)
      (3) 환경변수 BB_COOKIES_BROWSER 로 지정한 브라우저에서 직접 추출
          (예: set BB_COOKIES_BROWSER=chrome / edge / firefox / whale / brave)
    """
    host = (url or '').lower()
    site = None
    for name in ('instagram', 'tiktok', 'youtube', 'facebook', 'twitter'):
        if name in host:
            site = name
            break
    candidates = []
    if site:
        candidates += [os.path.join(APP_DIR, f'cookies_{site}.txt'),
                       os.path.join(OUT_DIR, f'cookies_{site}.txt')]
    candidates += [os.path.join(APP_DIR, 'cookies.txt'),
                   os.path.join(OUT_DIR, 'cookies.txt')]
    for ck in candidates:
        if os.path.exists(ck):
            return {'cookiefile': ck}
    br = os.environ.get('BB_COOKIES_BROWSER', '').strip().lower()
    if br:
        return {'cookiesfrombrowser': (br,)}
    return {}


def _base_opts(url):
    """모든 요청에 공통으로 붙는 옵션 — 재시도/타임아웃/봇차단 우회."""
    opts = {
        'noplaylist': True,
        'quiet': True,
        # no_warnings 를 끄지 않는다: 경고가 실패 원인인 경우가 많다.
        'no_warnings': False,
        'retries': 10,
        'fragment_retries': 10,
        'extractor_retries': 3,
        'socket_timeout': 30,
        'concurrent_fragment_downloads': 4,   # 롱폼 속도
        # 유튜브 봇차단("Sign in to confirm you're not a bot") 우회:
        # 여러 player client 를 순서대로 시도한다.
        'extractor_args': {
            'youtube': {'player_client': ['tv', 'web_safari', 'android', 'web']},
        },
    }

    # User-Agent 는 사이트별로 다르게 처리해야 한다 (실측으로 확인된 사항):
    #  · 틱톡/인스타 : 브라우저 UA 가 있어야 추출이 된다.
    #  · 유튜브      : android/tv player client 가 자기 전용 UA 를 쓰므로,
    #                  여기서 크롬 UA 로 덮어쓰면 미디어 URL 이 403 으로 거부된다.
    if 'youtube.com' not in (url or '').lower() and 'youtu.be' not in (url or '').lower():
        opts['http_headers'] = {
            'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                           '(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36'),
        }

    opts.update(_cookie_opts(url))
    return opts


def _resolve_path(info, tid):
    """실제 다운로드된 최종 파일 경로.

    [버그 수정] 기존 코드는 os.listdir(OUT_DIR) 결과의 첫 항목을 골랐다.
    롱폼은 video+audio 를 따로 받아 병합하므로 조각 파일(.f399.mp4 등)이
    남아있으면 그걸 집어서 깨진 결과가 나왔다. yt-dlp 가 알려주는
    requested_downloads[*].filepath 를 1순위로 쓴다.
    """
    for d in (info.get('requested_downloads') or []):
        p = d.get('filepath') or d.get('_filename')
        if p and os.path.exists(p):
            return p
    p = info.get('filepath') or info.get('_filename')
    if p and os.path.exists(p):
        return p

    # 폴백: tid 로 시작하는 파일 중 '조각'이 아닌 가장 큰 파일
    cands = []
    for f in os.listdir(OUT_DIR):
        if not f.startswith(tid) or '_frames' in f:
            continue
        if f.endswith('.part') or re.search(r'\.f\d+\.', f):   # 조각/미완성 제외
            continue
        full = os.path.join(OUT_DIR, f)
        if os.path.isfile(full):
            cands.append((os.path.getsize(full), full))
    if not cands:
        raise RuntimeError('다운로드된 파일을 찾지 못했습니다')
    return max(cands)[1]


def _friendly_error(exc):
    """yt-dlp 원문 에러를 사람이 읽을 수 있는 안내로 바꾼다."""
    msg = str(exc)
    low = msg.lower()
    if 'sign in to confirm' in low or 'not a bot' in low:
        return ('유튜브가 봇 확인을 요구합니다. cookies.txt 를 이 프로그램과 같은 폴더에 두거나, '
                '환경변수 BB_COOKIES_BROWSER=chrome 를 설정하고 다시 시도하세요. — ' + msg)
    if 'login required' in low or 'requires authentication' in low or 'rate-limit' in low:
        return ('로그인이 필요한 콘텐츠입니다. 해당 사이트에 로그인한 상태의 cookies.txt 가 필요합니다. — ' + msg)
    if 'unsupported url' in low or 'unable to extract' in low:
        return ('yt-dlp 가 이 사이트를 처리하지 못했습니다. 대부분 yt-dlp 가 낡아서입니다. '
                '`pip install -U yt-dlp` 로 업데이트하세요. — ' + msg)
    if 'ffmpeg' in low:
        return ('ffmpeg 문제입니다. `pip install -U imageio-ffmpeg` 를 실행하세요. — ' + msg)
    return msg


def _download(tid, url, mode, quality, enhance, clip_start, clip_end):
    task = _tasks[tid]

    def on_progress(d):
        if d.get('status') == 'downloading':
            total = d.get('total_bytes') or d.get('total_bytes_estimate')
            got = d.get('downloaded_bytes') or 0
            task['pct'] = round(got / total * 100, 1) if total else None
        elif d.get('status') == 'finished':
            task['pct'] = 100.0

    if mode == 'audio':
        fmt = 'bestaudio/best'
    elif quality and quality != 'best':
        h = int(quality)
        fmt = f'bestvideo[height<={h}]+bestaudio/best[height<={h}]/best'
    else:
        fmt = 'bestvideo+bestaudio/best'

    opts = _base_opts(url)
    opts.update({
        'outtmpl': os.path.join(OUT_DIR, f'{tid}.%(ext)s'),
        'format': fmt,
        'progress_hooks': [on_progress],
    })
    ff = _ffmpeg_for_ytdlp()
    if ff:
        opts['ffmpeg_location'] = ff
    if mode == 'audio':
        opts['postprocessors'] = [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3'}]
    else:
        opts['merge_output_format'] = 'mp4'

    start, end = _parse_time(clip_start), _parse_time(clip_end)
    if start is not None or end is not None:
        from yt_dlp.utils import download_range_func
        opts['download_ranges'] = download_range_func(
            None, [(start or 0.0, end if end is not None else float('inf'))])
        opts['force_keyframes_at_cuts'] = True

    try:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as first:
            # 병합 실패/포맷 없음 → 단일 파일 포맷으로 한 번 더 시도
            low = str(first).lower()
            if mode == 'video' and ('requested format' in low or 'merg' in low or 'ffmpeg' in low):
                task['note'] = '병합 실패 → 단일 파일 포맷으로 재시도'
                opts['format'] = 'best'
                opts.pop('merge_output_format', None)
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            else:
                raise

        path = _resolve_path(info, tid)
        title = (info.get('title') or 'download').strip()

        if mode == 'video' and enhance in ('ffmpeg', 'realesrgan'):
            task['state'] = 'enhancing'
            if enhance == 'ffmpeg':
                path = _enhance_ffmpeg(path, tid)
            else:
                path = _enhance_realesrgan(path, tid, info.get('fps'))

        # 파일명에 쓸 수 없는 문자 정리
        safe = re.sub(r'[\\/:*?"<>|]', '_', title)[:120]
        task['file'] = path
        task['name'] = safe + os.path.splitext(path)[1]
        task['state'] = 'done'
    except Exception as exc:
        task['state'] = 'error'
        task['error'] = _friendly_error(exc)


def _probe(url):
    popts = _base_opts(url)
    popts['skip_download'] = True
    with yt_dlp.YoutubeDL(popts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get('entries'):          # 플레이리스트/다중 항목이면 첫 항목
        info = info['entries'][0]
    heights = sorted({f.get('height') for f in info.get('formats', [])
                      if f.get('vcodec', 'none') != 'none' and f.get('height')}, reverse=True)
    return {
        'title': info.get('title'),
        'thumbnail': info.get('thumbnail'),
        'duration': info.get('duration'),
        'heights': heights,
    }


PAGE = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>뷰티블라썸 다운로더</title>
<style>
:root{--bg:#f2f2f7;--card:#fff;--text:#1c1c1e;--sub:#8e8e93;--fill:#e9e9eb;--accent:#e64980;--line:#d1d1d6;--warn:#e9a23b}
@media(prefers-color-scheme:dark){:root:not([data-theme]){--bg:#000;--card:#1c1c1e;--text:#fff;--sub:#8e8e93;--fill:#2c2c2e;--accent:#f783ac;--line:#38383a}}
:root[data-theme="dark"]{--bg:#000;--card:#1c1c1e;--text:#fff;--sub:#8e8e93;--fill:#2c2c2e;--accent:#f783ac;--line:#38383a}
*{box-sizing:border-box}
body{font-family:-apple-system,"SF Pro Text",system-ui,"Segoe UI",Roboto,sans-serif;
  background:var(--bg);color:var(--text);margin:0;padding:5vh 16px;-webkit-font-smoothing:antialiased}
.wrap{max-width:480px;margin:0 auto}
h1{font-size:1.5rem;font-weight:700;letter-spacing:-.02em;margin:0 0 1rem}
.card{background:var(--card);border-radius:18px;padding:18px;box-shadow:0 1px 3px rgba(0,0,0,.06);margin-bottom:14px}
label.fld{display:block;font-size:.78rem;color:var(--sub);margin:0 0 6px 2px;font-weight:600}
input[type=text],select{width:100%;border:none;background:var(--fill);color:var(--text);
  border-radius:12px;padding:13px 14px;font-size:1rem;outline:none;appearance:none}
.seg{display:flex;background:var(--fill);border-radius:11px;padding:2px}
.seg input{display:none}
.seg label{flex:1;text-align:center;padding:9px;border-radius:9px;font-size:.92rem;
  font-weight:600;cursor:pointer;color:var(--text);transition:.15s}
.seg input:checked+label{background:var(--card);box-shadow:0 1px 3px rgba(0,0,0,.12)}
.row{display:flex;gap:10px}.row>div{flex:1}
.preview{display:none;align-items:center;gap:12px;margin-top:4px}
.preview img{width:96px;height:54px;object-fit:cover;border-radius:8px;background:var(--fill)}
.preview .t{font-size:.9rem;font-weight:600;line-height:1.25;max-height:2.5em;overflow:hidden}
button.go{width:100%;border:none;background:var(--accent);color:#fff;font-size:1.05rem;
  font-weight:600;border-radius:14px;padding:15px;cursor:pointer;margin-top:4px}
button.go:disabled{opacity:.45}
button.ghost{border:none;background:var(--fill);color:var(--accent);font-weight:600;
  border-radius:12px;padding:13px 16px;cursor:pointer;font-size:.95rem}
.bar{height:6px;background:var(--fill);border-radius:3px;overflow:hidden;margin-top:6px;display:none}
.bar>i{display:block;height:100%;width:0;background:var(--accent);transition:width .3s}
#msg{font-size:.85rem;color:var(--sub);min-height:1.2em;margin:8px 2px 0;text-align:center;word-break:break-word}
.hint{font-size:.72rem;color:var(--sub);margin:6px 2px 0}
.head{display:flex;align-items:center;justify-content:space-between;margin-bottom:1rem}
.head h1{margin:0}
.theme{border:none;background:var(--fill);color:var(--text);width:40px;height:40px;
  border-radius:20px;font-size:1.15rem;cursor:pointer;line-height:1}
.quit{display:block;margin:18px auto 0;border:none;background:transparent;color:var(--sub);
  font-size:.8rem;cursor:pointer;text-decoration:underline}
.rangelabel{display:flex;justify-content:space-between;align-items:center;font-size:.82rem;font-weight:600;margin:2px 2px 0}
.mini{border:none;background:var(--fill);color:var(--accent);border-radius:8px;padding:4px 10px;font-size:.74rem;font-weight:600;cursor:pointer}
.slider{position:relative;height:34px}
.strack{position:absolute;top:15px;left:2px;right:2px;height:4px;border-radius:2px;background:var(--fill)}
.sfill{position:absolute;top:15px;height:4px;border-radius:2px;background:var(--accent)}
.slider input[type=range]{position:absolute;top:4px;left:0;width:100%;height:26px;margin:0;
  background:none;pointer-events:none;-webkit-appearance:none;appearance:none}
.slider input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;pointer-events:auto;
  width:22px;height:22px;border-radius:50%;background:#fff;border:2px solid var(--accent);
  box-shadow:0 1px 4px rgba(0,0,0,.3);cursor:pointer}
.slider input[type=range]::-moz-range-thumb{pointer-events:auto;width:22px;height:22px;
  border-radius:50%;background:#fff;border:2px solid var(--accent);cursor:pointer}
.banner{background:var(--warn);color:#000;border-radius:12px;padding:11px 13px;font-size:.82rem;
  font-weight:600;margin-bottom:14px;line-height:1.45}
.banner code{background:rgba(0,0,0,.16);padding:1px 6px;border-radius:5px;font-size:.94em}
</style></head><body><div class="wrap">
<div class="head"><h1>뷰티블라썸 다운로더</h1><button class="theme" id="theme" title="테마 전환">🌙</button></div>

{% if stale %}
<div class="banner">⚠️ yt-dlp 가 오래됐습니다 (현재 {{ ver }}).<br>
유튜브·틱톡·인스타 실패의 가장 흔한 원인입니다. 명령 프롬프트에서 <code>pip install -U yt-dlp</code> 실행 후 재시작하세요.</div>
{% endif %}

<div class="card">
  <label class="fld">링크</label>
  <div class="row">
    <div><input id="url" type="text" placeholder="영상/음원 링크 붙여넣기"></div>
    <button class="ghost" id="load">불러오기</button>
  </div>
  <div class="preview" id="prev"><img id="thumb"><div class="t" id="title"></div></div>
</div>

<div class="card">
  <label class="fld">형식</label>
  <div class="seg" style="margin-bottom:14px">
    <input type="radio" name="mode" id="m-v" value="video" checked><label for="m-v">영상 mp4</label>
    <input type="radio" name="mode" id="m-a" value="audio"><label for="m-a">음원 mp3</label>
  </div>
  <div class="row">
    <div><label class="fld">화질</label>
      <select id="quality"><option value="best">최고화질(원본)</option></select></div>
    <div><label class="fld">화질 향상</label>
      <select id="enhance">
        <option value="none">없음</option>
        <option value="ffmpeg">선명하게(빠름·2x)</option>
        <option value="realesrgan">AI 초해상(느림·GPU)</option>
      </select></div>
  </div>
  <div class="hint" id="ehint"></div>

  <label class="fld" style="margin-top:14px">구간 자르기 (선택)</label>
  <div id="cliprange" style="display:none">
    <div class="rangelabel"><span id="rlabel">전체 구간</span><button class="mini" type="button" id="rfull">전체</button></div>
    <div class="slider">
      <div class="strack"></div><div class="sfill" id="sfill"></div>
      <input type="range" id="rs" min="0" max="100" value="0" step="1">
      <input type="range" id="re" min="0" max="100" value="100" step="1">
    </div>
  </div>
  <div id="cliptext" class="row">
    <div><input id="cstart" type="text" placeholder="시작 예: 0:30"></div>
    <div><input id="cend" type="text" placeholder="끝 예: 1:45"></div>
  </div>
  <div class="hint">'불러오기'를 누르면 길이에 맞는 슬라이더가 나옵니다. 비우면 전체 다운로드.</div>
</div>

<button class="go" id="go">다운로드</button>
<div class="bar" id="bar"><i id="barfill"></i></div>
<p id="msg"></p>
<button class="quit" id="quit">종료</button>
</div>
<script>
const $=s=>document.querySelector(s);
const root=document.documentElement;
const effTheme=()=>root.dataset.theme||(matchMedia("(prefers-color-scheme:dark)").matches?"dark":"light");
const paintTheme=()=>{$("#theme").textContent=effTheme()==="dark"?"☀️":"🌙";};
(()=>{const s=localStorage.getItem("theme");if(s)root.dataset.theme=s;paintTheme();})();
$("#theme").onclick=()=>{const t=effTheme()==="dark"?"light":"dark";root.dataset.theme=t;localStorage.setItem("theme",t);paintTheme();};

let DUR=0;
const rs=$("#rs"),re=$("#re"),sfill=$("#sfill"),rlabel=$("#rlabel");
const fmt=s=>{s=Math.round(s);const h=(s/3600|0),m=(s%3600/60|0),x=s%60;
  return (h?h+":"+String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0");};
function paintRange(){
  let a=Math.min(+rs.value,+re.value),b=Math.max(+rs.value,+re.value);
  const pa=DUR?a/DUR*100:0,pb=DUR?b/DUR*100:0;
  sfill.style.left=pa+"%";sfill.style.width=(pb-pa)+"%";
  rlabel.textContent=(a<=0&&b>=DUR)?"전체 구간":fmt(a)+" ~ "+fmt(b)+"  ("+Math.round(b-a)+"초)";
}
rs.oninput=()=>{if(+rs.value>+re.value)rs.value=re.value;paintRange();};
re.oninput=()=>{if(+re.value<+rs.value)re.value=rs.value;paintRange();};
$("#rfull").onclick=()=>{rs.value=0;re.value=DUR;paintRange();};

const setBar=p=>{const b=$("#bar");if(p==null){b.style.display="none";return;}
  b.style.display="block";$("#barfill").style.width=p+"%";};
$("#enhance").onchange=()=>{const v=$("#enhance").value;
  $("#ehint").textContent = v==="realesrgan"
    ? "AI 초해상은 매우 느립니다(GPU 권장). vendor/ 에 realesrgan 바이너리 필요."
    : v==="ffmpeg" ? "lanczos 2배 확대 + 샤프 — 빠르지만 새 디테일은 생기지 않습니다." : "";};
$("#load").onclick=async()=>{
  const url=$("#url").value.trim(); if(!url)return;
  $("#load").disabled=true;$("#msg").textContent="정보 불러오는 중…";
  try{
    const r=await fetch("/probe",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({url})});
    const j=await r.json();
    if(!r.ok){$("#msg").textContent=j.error||"불러오기 실패";return;}
    const q=$("#quality");q.innerHTML='<option value="best">최고화질(원본)</option>';
    (j.heights||[]).forEach(h=>{const o=document.createElement("option");o.value=h;o.textContent=h+"p";q.appendChild(o);});
    if(j.thumbnail){$("#thumb").src=j.thumbnail;}
    $("#title").textContent=j.title||"";$("#prev").style.display="flex";
    DUR=Math.floor(j.duration||0);
    if(DUR>0){rs.max=re.max=DUR;rs.value=0;re.value=DUR;paintRange();
      $("#cliprange").style.display="block";$("#cliptext").style.display="none";}
    else{$("#cliprange").style.display="none";$("#cliptext").style.display="flex";}
    $("#msg").textContent="";
  }catch(e){$("#msg").textContent="불러오기 실패";}
  finally{$("#load").disabled=false;}
};
$("#go").onclick=async()=>{
  const url=$("#url").value.trim();
  if(!url){$("#msg").textContent="링크를 입력하세요";return;}
  let cs=$("#cstart").value,ce=$("#cend").value;
  if(DUR>0 && $("#cliprange").style.display!=="none"){
    const a=Math.min(+rs.value,+re.value),b=Math.max(+rs.value,+re.value);
    if(a<=0&&b>=DUR){cs="";ce="";}else{cs=String(a);ce=String(b);}
  }
  const body={url,mode:document.querySelector('input[name=mode]:checked').value,
    quality:$("#quality").value,enhance:$("#enhance").value,clip_start:cs,clip_end:ce};
  $("#go").disabled=true;setBar(0);$("#msg").textContent="시작 중…";
  let r,j;
  try{r=await fetch("/start",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});j=await r.json();}
  catch(e){$("#msg").textContent="요청 실패";$("#go").disabled=false;setBar(null);return;}
  if(!r.ok){$("#msg").textContent=j.error||"오류";$("#go").disabled=false;setBar(null);return;}
  const id=j.task_id;
  const poll=setInterval(async()=>{
    const s=await(await fetch("/status/"+id)).json();
    if(s.state==="running"){if(s.pct!=null)setBar(s.pct);$("#msg").textContent="다운로드 중… "+(s.pct!=null?s.pct+"%":"")+(s.note?" ("+s.note+")":"");}
    else if(s.state==="enhancing"){setBar(100);$("#msg").textContent="화질 향상 중… (오래 걸릴 수 있어요)";}
    else if(s.state==="done"){clearInterval(poll);setBar(100);$("#msg").textContent="완료: "+s.name;
      window.location="/file/"+id;$("#go").disabled=false;}
    else{clearInterval(poll);setBar(null);$("#msg").textContent="오류: "+(s.error||"");$("#go").disabled=false;}
  },800);
};
$("#quit").onclick=async()=>{try{await fetch("/quit",{method:"POST"});}catch(e){}
  $("#msg").textContent="종료되었습니다. 창을 닫으세요.";};
</script></body></html>"""


@app.get('/')
def home():
    return render_template_string(PAGE, stale=_ytdlp_stale(), ver=_ytdlp_version())


@app.post('/probe')
def probe():
    url = ((request.get_json(silent=True) or {}).get('url') or '').strip()
    if not url:
        return jsonify(error='URL을 입력하세요'), 400
    try:
        return jsonify(_probe(url))
    except Exception as exc:
        return jsonify(error=_friendly_error(exc)), 400


@app.post('/start')
def start():
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify(error='URL을 입력하세요'), 400
    tid = uuid.uuid4().hex[:10]
    _tasks[tid] = {'state': 'running', 'pct': None, 'name': None,
                   'file': None, 'error': None, 'note': None}
    threading.Thread(target=_download,
                     args=(tid, url, data.get('mode', 'video'),
                           data.get('quality', 'best'), data.get('enhance', 'none'),
                           data.get('clip_start'), data.get('clip_end')),
                     daemon=True).start()
    return jsonify(task_id=tid)


@app.get('/status/<tid>')
def status(tid):
    t = _tasks.get(tid)
    if not t:
        return jsonify(error='unknown task'), 404
    return jsonify(state=t['state'], pct=t['pct'], name=t['name'],
                   error=t['error'], note=t.get('note'))


@app.get('/file/<tid>')
def file(tid):
    t = _tasks.get(tid)
    if not t or t['state'] != 'done':
        return jsonify(error='not ready'), 404
    return send_file(t['file'], as_attachment=True, download_name=t['name'])


@app.post('/quit')
def quit_app():
    threading.Timer(0.3, lambda: os._exit(0)).start()
    return jsonify(ok=True)


@app.get('/health')
def health():
    ff = _ffmpeg_for_ytdlp()
    return jsonify(ffmpeg=ff, ffmpeg_ok=bool(ff and os.path.exists(ff)),
                   realesrgan=bool(_realesrgan()),
                   ytdlp=_ytdlp_version(), ytdlp_stale=_ytdlp_stale(),
                   cookies=bool(_cookie_opts('instagram.com')))


if __name__ == '__main__':
    threading.Timer(1.2, lambda: webbrowser.open('http://127.0.0.1:5000')).start()
    app.run(host='127.0.0.1', port=5000)
