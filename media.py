"""التحميل وأدوات الفيديو والصور (كله شغال على ffmpeg وyt-dlp وPillow)."""
import ipaddress
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

import yt_dlp
from PIL import Image, ImageOps

import texts as T

log = logging.getLogger("video_bot")
SAFE_ENV = {'PATH': os.environ.get('PATH', ''), 'LANG': 'C.UTF-8'}   # من غير توكن البوت
MAX_BYTES = 49_000_000          # تليجرام بيرفض اللي فوق 50 ميجا
MAX_SOURCE = 150_000_000
MAX_ENCODE_SECONDS = 600        # السيرفر المجاني ضعيف
ENCODE_TIMEOUT = 540
QUALITIES = {'h': [1080, 720, 480, 360], 'm': [480, 360], 'l': [360, 240]}
# كل الملفات المؤقتة هنا: بتتمسح بعد كل عملية، ومع كل تشغيل، وكل 10 دقايق لو حاجة فضلت
WORK = os.path.join(tempfile.gettempdir(), 'video_bot_work')
DownloadError = yt_dlp.utils.DownloadError


class Problem(Exception):
    """مشكلة ليها رسالة جاهزة للمستخدم."""


class TooBig(Problem):
    def __init__(self):
        super().__init__(T.E_BIG)


class Stopped(Exception):
    pass


def clean(older_than=0):
    os.makedirs(WORK, exist_ok=True)
    os.chmod(WORK, 0o711)
    for entry in os.scandir(WORK):
        try:
            if time.time() - entry.stat().st_mtime >= older_than:
                shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            pass


def workspace():
    return tempfile.TemporaryDirectory(dir=WORK, ignore_cleanup_errors=True)


# ---------- ffmpeg ----------
def ffmpeg_paths():
    paths = []
    try:
        import imageio_ffmpeg
        paths.append(imageio_ffmpeg.get_ffmpeg_exe())
    except (ImportError, RuntimeError):
        pass
    if shutil.which('ffmpeg'):
        paths.append(shutil.which('ffmpeg'))
    return list(dict.fromkeys(paths))


def ffmpeg(*args, out=None):
    """يشغّل ffmpeg، ولو نسخة فشلت يجرّب التانية."""
    problem = 'ffmpeg missing'
    for exe in ffmpeg_paths():
        run = subprocess.run([exe, '-y', '-nostdin', '-hide_banner', '-loglevel', 'error', '-threads', '2',
                              *map(str, args), *([out] if out else [])], capture_output=True, timeout=ENCODE_TIMEOUT, env=SAFE_ENV)
        if run.returncode == 0 and (out is None or (os.path.exists(out) and os.path.getsize(out))):
            return out
        problem = run.stderr.decode('utf-8', 'replace')[-300:]
        if 'matches no streams' in problem:
            raise Problem(T.E_NO_AUDIO)
    log.warning("ffmpeg: %s", problem)
    raise Problem(T.E_CONVERT)


def probe(path):
    """يرجّع (المدة بالثواني, العرض, الطول) زي ما بيتعرضوا على الشاشة."""
    text = ''
    for exe in ffmpeg_paths()[:1]:
        text = subprocess.run([exe, '-hide_banner', '-nostdin', '-i', path], capture_output=True,
                              timeout=60, env=SAFE_ENV).stderr.decode('utf-8', 'replace')
    found = re.search(r'Duration: (\d+):(\d+):([\d.]+)', text)
    seconds = int(found[1]) * 3600 + int(found[2]) * 60 + float(found[3]) if found else 0.0
    size = re.search(r'Video:.*?\b(\d{2,5})x(\d{2,5})\b', text)
    width, height = (int(size[1]), int(size[2])) if size else (0, 0)
    if re.search(r'rotation of -?90\.', text):
        width, height = height, width
    return seconds, width, height


def scale(side):
    """يصغّر الضلع الأقصر لـ side من غير ما يكبّر الفيديو الصغير."""
    return (f"scale=w='if(gt(iw,ih),-2,trunc(min({side},iw)/2)*2)':"
            f"h='if(gt(iw,ih),trunc(min({side},ih)/2)*2,-2)'")


def encode(source, out, side, crf, *before, extra=()):
    return ffmpeg(*before, '-i', source, '-map', '0:v:0', '-map', '0:a:0?', '-vf', scale(side),
                  '-c:v', 'libx264', '-preset', 'veryfast', '-crf', crf, '-pix_fmt', 'yuv420p',
                  '-c:a', 'aac', '-b:a', '96k', '-ac', '2', '-movflags', '+faststart', *extra, out=out)


# ---------- التحميل ----------
def check_public(url):
    """يمنع الروابط اللي بتوصل لشبكة السيرفر الداخلية."""
    try:
        host = urlsplit(url).hostname
        addresses = {a[4][0] for a in socket.getaddrinfo(host, None)} if host else set()
    except (OSError, ValueError):
        addresses = set()
    if not addresses or not all(ipaddress.ip_address(a.split('%')[0]).is_global for a in addresses):
        raise Problem(T.E_LINK)


def fetch(url, folder, job, limit, **extra):
    def watch(d):
        if job.stop.is_set():
            raise Stopped
        done, total = d.get('downloaded_bytes') or 0, d.get('total_bytes') or 0
        if max(done, total) > limit:
            raise TooBig
        whole = total or d.get('total_bytes_estimate') or 0
        if whole:
            job.percent = min(99, int(done * 100 / whole))

    options = {
        'outtmpl': os.path.join(folder, '%(format_id)s.%(ext)s'),
        'noplaylist': True,
        'playlist_items': '1',
        'quiet': True,
        'no_warnings': True,
        'noprogress': True,
        'logger': logging.getLogger('yt_dlp_quiet'),
        'socket_timeout': 30,
        'http_chunk_size': 10485760,
        'ffmpeg_location': next(iter(ffmpeg_paths()), None),
        'progress_hooks': [watch],
        **extra,
    }
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
    if info.get('entries') is not None:
        info = next(iter(info['entries']), None) or {}
    done = info.get('requested_downloads')
    if not done:
        raise DownloadError('no video in this link')
    return done[0]['filepath'], info


def video_options(side):
    return {'format': 'bv*+ba/b', 'merge_output_format': 'mp4',
            'format_sort': ['vcodec:h264', f'res:{side}', 'ext:mp4:m4a']}


def get_video(url, folder, job, mode):
    """يجرّب الجودة المطلوبة وينزل للأقل لو الحجم كبير، وآخر حل يضغط الفيديو."""
    for side in QUALITIES[mode]:
        sub = tempfile.mkdtemp(dir=folder)
        try:
            path, info = fetch(url, sub, job, MAX_BYTES, **video_options(side))
            if os.path.getsize(path) <= MAX_BYTES:
                return path, info
        except TooBig:
            pass
        shutil.rmtree(sub, ignore_errors=True)
    sub = tempfile.mkdtemp(dir=folder)
    path, info = fetch(url, sub, job, MAX_SOURCE, **video_options(360))
    seconds = probe(path)[0]
    if not 0 < seconds <= MAX_ENCODE_SECONDS:
        raise TooBig
    job.stage = 'shrink'
    rate = int(44_000_000 * 8 / seconds) - 96_000
    out = encode(path, os.path.join(folder, 'small.mp4'), 360, 28,
                 extra=('-maxrate', rate, '-bufsize', rate))
    if os.path.getsize(out) > MAX_BYTES:
        raise TooBig
    return out, info


def to_mp3(source, out):
    ffmpeg('-i', source, '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', '128k', out=out)
    if os.path.getsize(out) > MAX_BYTES:
        raise TooBig
    return out


def get_audio(url, folder, job):
    """يجرّب ملف الصوت، ولو طلع فاضي ياخد الصوت من الفيديو نفسه."""
    first = None
    for options in ({'format': 'ba/b'}, video_options(360), {'format': 'b/bv*+ba', 'merge_output_format': 'mp4'}):
        sub = tempfile.mkdtemp(dir=folder)
        try:
            path, info = fetch(url, sub, job, MAX_SOURCE, **options)
            return to_mp3(path, os.path.join(folder, 'audio.mp3')), info
        except Problem as e:
            first = first or e
        except DownloadError:
            if first is None:
                raise
        shutil.rmtree(sub, ignore_errors=True)
    raise first


# ---------- أدوات الفيديو ----------
def trim(source, folder, begin, end):
    seconds = probe(source)[0]
    if seconds and begin >= seconds:
        raise Problem(T.TRIM_OUT.format(duration=clock(seconds)))
    return encode(source, os.path.join(folder, 'part.mp4'), 720, 24, '-ss', begin, '-t', end - begin)


def key_frames(source):
    """أوقات الصور الأساسية، عشان نقسم من غير إعادة ضغط."""
    run = subprocess.run([ffmpeg_paths()[0], '-hide_banner', '-nostdin', '-skip_frame', 'nokey', '-i', source,
                          '-map', '0:v:0', '-an', '-fps_mode', 'passthrough', '-vf', 'showinfo', '-f', 'null', '-'],
                         capture_output=True, timeout=ENCODE_TIMEOUT, env=SAFE_ENV)
    return [float(x) for x in re.findall(r'pts_time:\s*([\d.]+)', run.stderr.decode('utf-8', 'replace'))]


def split(source, folder, length, most=12):
    seconds = probe(source)[0]
    if seconds <= length:
        raise Problem(T.SPLIT_SHORT)
    if seconds > length * most:
        raise Problem(T.SPLIT_LONG)
    cuts, start, frames = [], 0.0, key_frames(source)
    while seconds - start > length:
        near = [f for f in frames if start + length * 0.5 < f <= start + length - 0.2]
        if not near:
            cuts = None
            break
        start = near[-1]
        cuts.append(start)
    pattern = os.path.join(folder, 'part_%02d.mp4')
    if cuts:
        ffmpeg('-i', source, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'segment', '-segment_times',
               ','.join(f'{c - 0.02:.3f}' for c in cuts), '-reset_timestamps', '1',
               '-segment_format_options', 'movflags=+faststart', pattern)
        parts = sorted(os.path.join(folder, f) for f in os.listdir(folder) if f.startswith('part_'))
        if len(parts) <= most and all(probe(p)[0] <= length + 0.5 for p in parts):
            return parts
        for p in parts:
            os.remove(p)
    if seconds > MAX_ENCODE_SECONDS:
        raise Problem(T.TOO_LONG_TOOL)
    parts, start = [], 0
    while start < seconds - 0.3:
        parts.append(encode(source, pattern % len(parts), 720, 25, '-ss', start, '-t', length))
        start += length
    return parts


def shrink(source, folder):
    if probe(source)[0] > MAX_ENCODE_SECONDS:
        raise Problem(T.TOO_LONG_TOOL)
    out = encode(source, os.path.join(folder, 'small.mp4'), 480, 31)
    if os.path.getsize(out) > os.path.getsize(source) * 0.9:
        raise Problem(T.SMALL_ALREADY)
    return out


def gif(source, folder):
    return ffmpeg('-t', 10, '-i', source, '-map', '0:v:0', '-an', '-vf', scale(360) + ',fps=20',
                  '-c:v', 'libx264', '-preset', 'veryfast', '-crf', 27, '-pix_fmt', 'yuv420p',
                  '-movflags', '+faststart', out=os.path.join(folder, 'gif.mp4'))


def mute(source, folder):
    return ffmpeg('-i', source, '-map', '0:v:0', '-c', 'copy', '-an', '-movflags', '+faststart',
                  out=os.path.join(folder, 'mute.mp4'))


def frame(source, folder):
    """صورة من نص الفيديو."""
    return ffmpeg('-ss', f'{probe(source)[0] / 2:.2f}', '-i', source, '-map', '0:v:0', '-frames:v', 1, '-q:v', 2,
                  out=os.path.join(folder, 'frame.jpg'))


def speed(source, folder, rate):
    if probe(source)[0] / rate > MAX_ENCODE_SECONDS:
        raise Problem(T.TOO_LONG_TOOL)
    out = os.path.join(folder, 'speed.mp4')
    video = ['-i', source, '-map', '0:v:0', '-vf', f'setpts=PTS/{rate},fps=30,{scale(720)}', '-c:v', 'libx264',
             '-preset', 'veryfast', '-crf', 25, '-pix_fmt', 'yuv420p', '-movflags', '+faststart']
    try:
        return ffmpeg(*video, '-map', '0:a:0', '-af', f'atempo={rate}', '-c:a', 'aac', '-b:a', '96k', out=out)
    except Problem as error:
        if str(error) != T.E_NO_AUDIO:
            raise
        return ffmpeg(*video, out=out)


# ---------- أدوات الصوت ----------
def voice(source, folder):
    return ffmpeg('-i', source, '-map', '0:a:0', '-c:a', 'libopus', '-b:a', '40k', '-ac', 1, '-ar', 48000,
                  out=os.path.join(folder, 'voice.ogg'))


def cut_audio(source, folder, begin, end):
    seconds = probe(source)[0]
    if seconds and begin >= seconds:
        raise Problem(T.TRIM_OUT.format(duration=clock(seconds)))
    return ffmpeg('-ss', begin, '-t', end - begin, '-i', source, '-map', '0:a:0', '-c:a', 'libmp3lame', '-b:a', '128k',
                  out=os.path.join(folder, 'cut.mp3'))


def fast_audio(source, folder, rate=1.5):
    return ffmpeg('-i', source, '-map', '0:a:0', '-af', f'atempo={rate}', '-c:a', 'libmp3lame', '-b:a', '128k',
                  out=os.path.join(folder, 'fast.mp3'))


def cover(url, folder):
    """صورة غلاف الفيديو من غير ما نحمّله."""
    with yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'noplaylist': True, 'playlist_items': '1',
                           'socket_timeout': 30, 'logger': logging.getLogger('yt_dlp_quiet')}) as ydl:
        info = ydl.extract_info(url, download=False, process=True)
        if info.get('entries') is not None:
            info = next(iter(info['entries']), None) or {}
        picture = info.get('thumbnail')
        if not picture:
            raise Problem(T.COVER_NONE)
        check_public(picture)
        data = ydl.urlopen(picture).read(15_000_000)
    raw, out = os.path.join(folder, 'raw'), os.path.join(folder, 'cover.jpg')
    with open(raw, 'wb') as f:
        f.write(data)
    with Image.open(raw) as image:
        image = image.convert('RGB')
        image.thumbnail((2560, 2560))
        image.save(out, quality=92)
    return out, info


# ---------- الصور ----------
def fix_code(text):
    """المكتبة ساعات بتفتكر العربي القصير صيني، فنرجّعه لأصله."""
    for name in ('big5', 'cp932'):
        try:
            fixed = text.encode(name).decode('utf-8')
        except UnicodeError:
            continue
        if re.search(r'[\u0621-\u064a]', fixed):
            return fixed
    return text


def read_qr(source):
    from pyzbar import pyzbar
    with Image.open(source) as image:
        image = ImageOps.exif_transpose(image).convert('L')
        image.thumbnail((2000, 2000))
        found = [fix_code(c.data.decode('utf-8', 'replace')) for c in pyzbar.decode(image)]
    if not found:
        raise Problem(T.QR_NONE)
    return '\n\n'.join(dict.fromkeys(found))


def light(image, side):
    """يصغّر الصورة وهي بتتفتح، عشان الصور الكبيرة ما توقّعش السيرفر."""
    image.draft('RGB', (side, side))
    if image.width * image.height > 40_000_000:
        raise Problem(T.PHOTO_HUGE)
    image.thumbnail((side, side))
    return ImageOps.exif_transpose(image)


def sticker(source, out):
    with Image.open(source) as image:
        image = light(image, 1024).convert('RGBA')
        ratio = 512 / max(image.size)
        image = image.resize([max(1, round(s * ratio)) for s in image.size], Image.Resampling.LANCZOS)
        for quality in (90, 70, 50, 30):
            image.save(out, 'WEBP', quality=quality)
            if os.path.getsize(out) <= 500_000:
                break
    return out


def add_page(source, pdf):
    """يضيف صورة للملف واحدة واحدة عشان الرام."""
    with Image.open(source) as image:
        image = light(image, 2000)
        if image.mode in ('RGBA', 'LA', 'P'):
            image = image.convert('RGBA')
            page = Image.new('RGB', image.size, 'white')
            page.paste(image, mask=image.getchannel('A'))
        else:
            page = image.convert('RGB')
        page.save(pdf, 'PDF', resolution=150, append=os.path.exists(pdf))


# ---------- مساعدات ----------
def clock(seconds):
    minutes, second = divmod(int(round(seconds)), 60)
    hour, minute = divmod(minutes, 60)
    return f'{hour}:{minute:02}:{second:02}' if hour else f'{minute}:{second:02}'


def size_text(count):
    return f'{count / 1_000_000:.1f} MB'


def parse_range(text):
    """'0:10 - 0:40' -> (10, 40) وبيفهم الأرقام العربي."""
    text = ''.join(str(int(c)) if c.isdecimal() else c for c in text)
    found = re.findall(r'\d+(?::\d{1,2}){0,2}', text)
    if len(found) != 2:
        return None
    times = []
    for item in found:
        value = 0
        for piece in item.split(':'):
            value = value * 60 + int(piece)
        times.append(value)
    return (times[0], times[1]) if times[0] < times[1] else None


clean()


def explain(error):
    if isinstance(error, Problem):
        return str(error)
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired, Stopped)):
        return T.E_SLOW
    text = str(error).lower()
    for words, answer in (
        (('not a bot', 'http error 429', 'rate-limit', 'rate limit'), T.E_REFUSED),
        (('private', 'login', 'log in', 'sign in', 'cookies'), T.E_PRIVATE),
        (('unsupported url',), T.E_SITE),
        (('no video',), T.E_NO_VIDEO),
        (('not available in your', 'geo'), T.E_REGION),
        (('unavailable', 'removed', 'deleted', 'http error 404', 'not found', 'does not exist'), T.E_GONE),
    ):
        if any(w in text for w in words):
            return answer
    return T.E_OTHER
