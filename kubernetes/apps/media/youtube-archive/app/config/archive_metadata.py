#!/usr/bin/env python3
"""Save everything the viewer needs with the videos, before YouTube loses it.

Sidecars go in a "metadata" folder inside each channel, so the channel folder lists only videos.
Adds missing files only: channel info and art, thumbnails, info.json (with comments) and
subtitles. Records which videos are still on YouTube in availability.json. Existing files
are never changed; availability.json is the only file this rewrites.

The first root is authoritative and the only one written to. Videos that exist only in the
other roots get their sidecars there too, including copies of any they already have.
"""
import json, os, re, shutil, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

ROOTS = [Path(p) for p in os.environ.get('ARCHIVE_ROOTS', '/archive/basalt,/archive/granite').split(',') if p]
STATE = Path(os.environ.get('STATE_FILE', ROOTS[0] / 'availability.json'))
DEADLINE = time.time() + float(os.environ.get('MAX_RUNTIME_MIN', 240)) * 60
RECHECK = float(os.environ.get('RECHECK_DAYS', 30)) * 86400
CHECK_DELAY = float(os.environ.get('CHECK_DELAY', 0.7))
INFO_DELAY = float(os.environ.get('INFO_DELAY', 5))
LIMIT = int(os.environ.get('LIMIT', 0))
SUB_LANGS = os.environ.get('SUB_LANGS', 'en,en-US,en-GB,en-CA,en-AU,en-orig').split(',')

VIDEO = {'.mp4', '.mkv', '.webm'}
IMAGE = {'.jpg', '.jpeg', '.png', '.webp'}
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36', 'Accept-Language': 'en-US,en;q=0.9'}
SIDECARS = 'metadata'
FOLDER = re.compile(r'\[(UC[\w-]{22})\]$')
FRAGMENT = re.compile(r'\.f\d+(-\w+)?$')


class Blocked(Exception):
    """YouTube is refusing us; carrying on would only make it worse."""


def log(*a): print(time.strftime('%H:%M:%S'), *a, flush=True)
def out_of_time(): return time.time() > DEADLINE


def looks_random(s): return bool(re.search('[A-Z]', s) and re.search('[a-z]', s) and re.search(r'[\d_-]|[a-z][A-Z]', s))


def video_id(stem):
    if m := re.search(r'\[([\w-]{11})\]$', stem): return m[1]
    if (m := re.match(r'S\d+E\d+ - ([\w-]{11}) - ', stem)) and looks_random(m[1]): return m[1]
    if (m := re.search(r'.-([\w-]{11})$', stem)) and looks_random(m[1]): return m[1]
    return None


def split(name):
    """'Title [id].en-GB.vtt' -> ('Title [id]', kind)"""
    if name.endswith('.info.json'): return name[:-10], 'info'
    stem, ext = os.path.splitext(name)
    if ext.lower() in VIDEO: return FRAGMENT.sub('', stem), 'video'
    if ext.lower() in IMAGE: return stem, 'image'
    if ext.lower() == '.vtt': return re.sub(r'\.[a-zA-Z]{2,3}(-\w+)*$', '', stem), 'sub'
    return stem, None


def scan():
    """'have' is what the first root holds; 'elsewhere' maps kinds to files in later roots."""
    videos, channels, home = {}, {}, {}
    for root in ROOTS:
        main, found = root == ROOTS[0], 0
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x[0] not in '@#.']
            folder = Path(d)
            if folder.name == SIDECARS: folder = folder.parent
            m = FOLDER.search(folder.name) if folder != root else None
            # The same channel may be named differently in each root.
            target = home.setdefault(m[1], ROOTS[0] / folder.relative_to(root)) if m else ROOTS[0] / folder.relative_to(root)
            c = channels.setdefault(m[1], {'folder': target, 'have': set(), 'elsewhere': {}}) if m else None
            for f in files:
                if f.startswith('.'): continue
                stem, kind = split(f)
                if c and f'[{m[1]}].' in f:
                    kind = 'info' if kind == 'info' else 'banner' if '.banner' in f else 'avatar' if kind == 'image' else None
                    item = c
                elif kind and (vid := video_id(stem)):
                    item = videos.setdefault(vid, {'have': set(), 'elsewhere': {}, 'stem': None})
                    if kind == 'video':
                        found += 1
                        item['stem'] = item['stem'] or target / stem
                else: continue
                if not kind: continue
                if main: item['have'].add(kind)
                elif kind != 'video': item['elsewhere'].setdefault(kind, []).append(Path(d) / f)
        if not found:
            if main: sys.exit(f'no videos under {root}: refusing to continue')
            log(f'no videos under {root}, continuing without it')
    return {k: v for k, v in videos.items() if v['stem']}, channels


def adopt(item, folder):
    """Copy sidecars that only another root has into the first root."""
    copied = 0
    for kind, sources in item['elsewhere'].items():
        if kind in item['have']: continue
        for src in sources: copied += write_new(sidecar(folder / 'x', '').with_name(src.name), src.read_bytes())
        item['have'].add(kind)
    return copied


def write_new(path, data):
    """Create a file atomically, and never replace one that already exists."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.archiver-')
    try:
        with os.fdopen(fd, 'wb') as f: f.write(data)
        os.chmod(tmp, 0o644)
        # link() fails if the target exists, closing the check-then-write gap.
        try: os.link(tmp, path)
        except FileExistsError: return False
        return True
    finally: os.unlink(tmp)


def sidecar(stem, suffix):
    folder = stem.parent / SIDECARS
    folder.mkdir(parents=True, exist_ok=True)
    return folder / (stem.name + suffix)


def fetch(url, timeout=20):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            if '/sorry/' in r.url: raise Blocked(url)
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        if e.code == 429: raise Blocked(url) from e
        return e.code, b''


def classify(p):
    """Map YouTube's playabilityStatus to (status, reason)."""
    status, reason = p.get('status'), p.get('reason') or next(iter(p.get('messages') or []), '')
    sub = re.search(r'"subreason": \{"simpleText": "([^"]+)"', json.dumps(p.get('errorScreen') or {}))
    text = '. '.join(x for x in (reason, sub and sub[1]) if x)
    if status == 'LOGIN_REQUIRED':
        if re.search('private', reason, re.I): return 'private', text
        if re.search('bot', reason, re.I): raise Blocked(reason)
        return 'available', None
    if status in ('OK', 'CONTENT_CHECK_REQUIRED', 'AGE_VERIFICATION_REQUIRED', 'AGE_CHECK_REQUIRED', 'LIVE_STREAM_OFFLINE'): return 'available', None
    if status == 'UNPLAYABLE':
        return ('restricted' if re.search('members|join this channel|country|purchase|rent|premium', text, re.I) else 'removed'), text
    if status == 'ERROR': return ('private' if re.search('private', text, re.I) else 'removed'), text or 'Video unavailable'
    return 'unknown', None


def check(vid):
    watch = f'https://www.youtube.com/watch?v={vid}'
    code, _ = fetch('https://www.youtube.com/oembed?format=json&url=' + urllib.parse.quote(watch, safe=''))
    if code == 200: return 'available', None
    # oEmbed also refuses videos that only disable embedding, so the watch page decides.
    _, html = fetch(watch + '&hl=en')
    m = re.search(rb'ytInitialPlayerResponse\s*=\s*(\{.+?\});(?:var|</script>)', html, re.S)
    try: return classify(json.loads(m[1])['playabilityStatus']) if m else ('unknown', None)
    except (ValueError, KeyError): return 'unknown', None


class State:
    def __init__(self):
        self.data = json.loads(STATE.read_text()) if STATE.exists() else {'videos': {}, 'channels': {}}
        self.dirty = 0

    def put(self, kind, key, status, reason=None):
        old = self.data[kind].get(key, {})
        if status == 'unknown' and old: return
        now = int(time.time() * 1000)
        new = {'status': status, 'reason': reason, 'checked': now}
        if status in ('removed', 'private'): new['gone_since'] = old.get('gone_since') or now
        self.data[kind][key] = {k: v for k, v in new.items() if v is not None}
        self.dirty += 1
        if self.dirty >= 100: self.save()

    def stale(self, kind, key):
        return time.time() - self.data[kind].get(key, {}).get('checked', 0) / 1000 > RECHECK

    def save(self):
        if not self.dirty: return
        tmp = STATE.with_name('.availability.json.tmp')
        tmp.write_text(json.dumps(self.data, separators=(',', ':')))
        os.replace(tmp, STATE)
        self.dirty = 0


def image(url, minimum=2000):
    code, data = fetch(url)
    # Missing thumbnails come back as a tiny grey placeholder.
    return data if code == 200 and len(data) > minimum else None


def ydl(**opts):
    # The container ships yt-dlp as a single-file zipapp, which is importable once on the path.
    if (exe := shutil.which('yt-dlp')) and exe not in sys.path: sys.path.append(exe)
    import yt_dlp
    class Quiet:
        def debug(self, m): pass
        info = debug
        def warning(self, m): pass
        def error(self, m): pass
    return yt_dlp.YoutubeDL({'quiet': True, 'skip_download': True, 'logger': Quiet(), 'ignore_no_formats_error': True, 'cachedir': os.environ.get('YTDLP_CACHE', '/tmp/yt-dlp'), **opts})


def raise_if_blocked(e):
    if re.search(r'not a bot|429|too many requests|rate.?limit', str(e), re.I): raise Blocked(str(e)[:200]) from e


def archive_channel(key, c, state):
    if {'info', 'avatar', 'banner'} <= c['have'] and not state.stale('channels', key): return False
    if state.data['channels'].get(key, {}).get('status') and not state.stale('channels', key): return False
    try:
        with ydl(playlist_items='0', extract_flat=True) as y:
            info = y.sanitize_info(y.extract_info(f'https://www.youtube.com/channel/{key}/videos', download=False))
    except Exception as e:
        raise_if_blocked(e)
        gone = re.search('terminated|does not exist|not available|404', str(e), re.I)
        state.put('channels', key, 'removed' if gone else 'unknown', str(e)[:200] if gone else None)
        return True
    state.put('channels', key, 'active')
    info.pop('entries', None)
    stem = c['folder'] / f"{re.sub('[/\\x00]', '_', info.get('channel') or key)} - Videos [{key}]"
    if 'info' not in c['have']: write_new(sidecar(stem, '.info.json'), json.dumps(info, ensure_ascii=False).encode())
    art = {t.get('id'): t['url'] for t in info.get('thumbnails') or []}
    for kind in ('avatar', 'banner'):
        if kind not in c['have'] and (url := art.get(f'{kind}_uncropped')) and (data := image(url)):
            write_new(sidecar(stem, f'.{kind}_uncropped.jpg'), data)
    return True


def archive_thumbnail(vid, v):
    if 'image' in v['have']: return False
    data = image(f'https://i.ytimg.com/vi/{vid}/maxresdefault.jpg') or image(f'https://i.ytimg.com/vi/{vid}/hqdefault.jpg')
    return bool(data and write_new(sidecar(v['stem'], '.jpg'), data))


# Expired stream links and machine translations, about 95% of a raw info.json.
DROP = ('formats', 'automatic_captions', 'requested_formats', 'requested_subtitles', 'url', 'http_headers', 'fragments', 'manifest_url', '_format_sort_fields')


def archive_info(vid, v):
    args = {'youtube': {'comment_sort': ['top'], 'max_comments': os.environ.get('MAX_COMMENTS', '100,50,50,5').split(',')}}
    with ydl(getcomments=True, extractor_args=args) as y:
        try: info = y.sanitize_info(y.extract_info(f'https://www.youtube.com/watch?v={vid}', download=False))
        except Exception as e:
            raise_if_blocked(e)
            log('no metadata for', vid, str(e)[:120])
            return False
        subs = {**(info.get('automatic_captions') or {}), **(info.get('subtitles') or {})}
        manual = info.get('subtitles') or {}
        for k in DROP: info.pop(k, None)
        info['epoch'] = int(time.time())
        write_new(sidecar(v['stem'], '.info.json'), json.dumps(info, ensure_ascii=False).encode())
        # Subtitles are optional extras: YouTube often refuses them, and that must not cost us the metadata.
        wanted = [l for l in SUB_LANGS if l in manual] or [l for l in SUB_LANGS if l in subs and l.endswith('-orig')]
        for lang in wanted if 'sub' not in v['have'] else []:
            url = next((s['url'] for s in subs[lang] if s.get('ext') == 'vtt'), None)
            try: write_new(sidecar(v['stem'], f'.{lang}.vtt'), y.urlopen(url).read())
            except Exception as e: log('no subtitles for', vid, lang, str(e)[:80])
    return True


def run(name, items, fn, delay):
    done = 0
    for item in items[:LIMIT or None]:
        if out_of_time(): log(f'{name}: out of time, {len(items) - done} left for the next run'); return
        try: worked = fn(*item)
        except Blocked: raise
        except Exception as e: worked = True; log(f'{name}: {item[0]} failed: {type(e).__name__}: {str(e)[:150]}')
        done += 1
        if done % 250 == 0: log(f'{name}: {done}/{len(items)}')
        if worked: time.sleep(delay)
    log(f'{name}: finished {done}')


def main():
    videos, channels = scan()
    state = State()
    copied = 0
    for item in [*channels.values(), *videos.values()]:
        if out_of_time(): break
        try: copied += adopt(item, item['folder'] if 'folder' in item else item['stem'].parent)
        except OSError as e: log('could not copy:', str(e)[:200])
    log(f'copied {copied} sidecars into {ROOTS[0]}')
    def check_one(vid, v):
        state.put('videos', vid, *check(vid))
        if state.data['videos'].get(vid, {}).get('status') == 'available': archive_thumbnail(vid, v)
        return True
    due = sorted((i for i in videos.items() if state.stale('videos', i[0])), key=lambda i: state.data['videos'].get(i[0], {}).get('checked', 0))
    log(f'{len(videos)} videos, {len(channels)} channels, {len(due)} availability checks due')
    try:
        run('channels', list(channels.items()), lambda k, c: archive_channel(k, c, state), CHECK_DELAY)
        run('availability', due, check_one, CHECK_DELAY)
        status = lambda vid: state.data['videos'].get(vid, {}).get('status')
        run('metadata', [i for i in videos.items() if 'info' not in i[1]['have'] and status(i[0]) in ('available', None)], archive_info, INFO_DELAY)
    except Blocked as e: log('YouTube is limiting requests, stopping until the next run:', str(e)[:150])
    finally: state.save()


if __name__ == '__main__': main()
