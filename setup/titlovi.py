#!/usr/bin/env python3
import argparse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
from getpass import getpass
import json
from datetime import timedelta
import os
from pathlib import Path
import functools
import hashlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

USER_AGENT = 'TitloviCLI v1.0'
LANGS = ('hr', 'sr', 'bs', 'en')
MIN_VIDEO_BYTES = 100_000_000
VIDEO = set('mkv mp4 avi mov m4v webm mpg mpeg ts m2ts mts wmv flv ogv vob divx asf 3gp 3g2 f4v mxf rm rmvb mk3d m2v qt mpeg4'.split())


_source = None
# Poruke koje se upisuju u ~/.titlovi-cli.log; ostalo ide samo na ekran (i u journal kod monitora).
LOGGED = ('Sačuvan:', 'Nema titla:', 'Kvota posle preuzimanja:', 'Stabilnost:', 'Downloads:',
          'Titl usklađen', 'Upozorenje:', 'Usklađivanje titla nije', 'Ugrađen titl', 'Kodna strana',
          'HTTP ', 'Provera nije završena', 'Pauza do', 'Stanje monitora', 'Prijava nije uspela',
          'usklađen po zvuku', 'usklađivanje po zvuku', 'Preimenovan u', 'Ne preimenujem', 'Folder preimenovan', 'preimenovanje foldera', 'AI prevod')
LOG_LIMIT = 1_000_000


def report(*parts, **kwargs):
    global _source
    print(*parts, **kwargs)
    if not _source:
        return
    message = ' '.join(map(str, parts)).strip()
    message = re.sub(r'https?://\S+', '[URL]', message)
    message = message.replace('\r', ' ').replace('\n', ' ')
    log_path = Path.home() / '.titlovi-cli.log'
    try:
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(log_path, flags, 0o600)
        os.close(fd)
        os.chmod(log_path, 0o600, follow_symlinks=False)
        os.utime(log_path, None, follow_symlinks=False)
        if any(key in message for key in LOGGED) or message == 'Nema titla.':
            if log_path.stat().st_size > LOG_LIMIT:
                os.replace(log_path, log_path.with_name(log_path.name + '.1'))
            stamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            with log_path.open('a', encoding='utf-8', errors='replace') as log:
                log.write(f'{stamp} [{_source}] {message}\n')
    except OSError as exc:
        _source = None
        print('Ne mogu da ažuriram log:', exc, file=sys.stderr)

def fingerprint(path):
    size = path.stat().st_size
    if size < 131072:
        return None
    total = size
    with path.open('rb') as stream:
        for offset in (0, size - 65536):
            stream.seek(offset)
            block = stream.read(65536)
            if len(block) != 65536:
                raise OSError('Fajl je promenjen tokom čitanja')
            total += sum(struct.unpack('<8192Q', block))
    return f'{total % (1 << 64):016x}'


def title_key(value):
    return ''.join(c for c in value.casefold() if c.isalnum())


RELEASE_TAGS = re.compile(
    r'\b(?:\d{3,4}[pi]|4k|bluray|blu-ray|web[- ]?(?:dl|rip)|hdtv|dvdrip|[xh]26[45]|hevc|remux)\b',
    re.IGNORECASE)


def last_year(name, pattern=r'\b(19\d\d|20\d\d)\b'):
    """Poslednja godina u imenu ispred koje postoji naslov (Grad 2049 2017 → 2017)."""
    for match in reversed(list(re.finditer(pattern, name))):
        if name[:match.start()].strip(' [(-_.,'):
            return match
    return None


def series_matches(query, parent_title):
    """Da li naslov serije sa servera odgovara nazivu iz imena fajla (godina na kraju je opciona)."""
    def variants(value):
        key = title_key(value)
        return {key, re.sub(r'(?:19|20)\d\d$', '', key)} - {''}
    return bool(variants(query) & variants(parent_title))


def movie_info(path, title, year):
    for file in (path.with_suffix('.nfo'), path.parent / 'movie.nfo'):
        try:
            if file.is_symlink() or not file.is_file() or file.stat().st_size > 1_000_000:
                continue
            root = ET.parse(file).getroot()
        except (ET.ParseError, OSError, LookupError, ValueError):
            continue
        if root.tag != 'movie':
            continue
        date = root.findtext('year', '').strip()
        if year and date and year != date:
            continue
        names = [root.findtext(k, '').strip() for k in ('originaltitle', 'title')]
        if file.name == 'movie.nfo' and not any(
                title_key(n) and title_key(n) in (title_key(title), title_key(title.split(' - ')[0]))
                for n in names):
            continue
        raw = (root.findtext('imdbid') or root.findtext("uniqueid[@type='imdb']") or root.findtext('id') or '').strip()
        if re.fullmatch(r'(?:tt)?[0-9]{5,12}', raw):
            return str(int(raw.removeprefix('tt'))), next((n for n in names if n), title)


def series_imdb_id(path, title):
    """IMDb broj serije iz tvshow.nfo (folder epizode ili folder iznad), ako se naziv poklapa."""
    for folder in (path.parent, path.parent.parent):
        file = folder / 'tvshow.nfo'
        try:
            if file.is_symlink() or not file.is_file() or file.stat().st_size > 1_000_000:
                continue
            root = ET.parse(file).getroot()
        except (ET.ParseError, OSError, LookupError, ValueError):
            continue
        if root.tag != 'tvshow' or not any(
                series_matches(title, root.findtext(k, '')) for k in ('title', 'originaltitle')):
            continue
        raw = (root.findtext('imdb_id') or root.findtext('imdbid')
               or root.findtext("uniqueid[@type='imdb']") or '').strip()
        if re.fullmatch(r'(?:tt)?[0-9]{5,12}', raw):
            return str(int(raw.removeprefix('tt')))
    return None


def search_params(path):
    name = re.sub(r'[._]+', ' ', path.stem.lower()).strip()
    params = {}
    digest = fingerprint(path)
    if digest:
        params['moviehash'] = digest
    episode = re.search(r'\b(?:s(\d{1,2})\s*e|(\d{1,2})x)(\d{1,3})\b', name)
    if episode:
        params.update(season_number=int(episode[1] or episode[2]), episode_number=int(episode[3]))
        name = name[:episode.start()]
    else:
        name = RELEASE_TAGS.split(name)[0]
        year = last_year(name)
        if year:
            params['year'] = year[1]
            name = name[:year.start()]
    title = name.strip(' []()-')
    if title:
        params['query'] = title
        if episode:
            series = series_imdb_id(path, title)
            if series:
                params['parent_imdb_id'] = series
        else:
            info = movie_info(path, title, params.get('year'))
            if info:
                params['imdb_id'], params['query'] = info
    return params


def secret(prompt):
    print(f'  {prompt} (unos je skriven, potvrdi sa Enter): ', end='', flush=True)
    return getpass('')


def save_password(path, config, password):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as tmp:
        try:
            json.dump(dict(config, password=password), tmp, indent=2)
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def open_with_retry(request, timeout):
    for attempt in range(4):
        try:
            return urlopen(request, timeout=timeout)
        except HTTPError as exc:
            if exc.code != 429 or attempt == 3:
                raise
            value = (exc.headers or {}).get('Retry-After', '').strip()
            exc.close()
            try:
                delay = int(value) if value.isdecimal() else math.ceil(
                    parsedate_to_datetime(value).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                delay = 5 * 2 ** attempt
            delay = max(1, delay)
            report(f'  HTTP 429 — čekam {delay} s, zatim pokušavam ponovo ({attempt+1}/3).', flush=True)
            time.sleep(delay)


def quota_status(data):
    if not isinstance(data, dict):
        return ''
    parts = []
    remaining = data.get('remaining')
    if re.fullmatch(r'-?\d+', str(remaining)):
        parts.append(f'Preostalo preuzimanja: {max(0, int(remaining))}')
    reset = data.get('reset_time_utc')
    if reset and reset != 'N/A':
        try:
            stamp = datetime.fromisoformat(str(reset).replace('Z', '+00:00'))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            reset = stamp.astimezone().strftime('%d.%m.%Y. %H:%M:%S %Z')
        except (ValueError, OverflowError):
            pass
        parts.append(f'Obnova kvote: {reset}')
    elif data.get('reset_time') not in (None, '', 'N/A'):
        parts.append(f"Do obnove kvote: {data['reset_time']}")
    return ' · '.join(parts)


TOKEN_LIFETIME = 23 * 3600


class API:
    exhausted = False
    reset_utc = None

    def __init__(self):
        self.base = 'https://api.opensubtitles.com/api/v1/'
        self.config_path = Path.home() / '.config' / 'titlovi' / 'config.json'
        self.token_path = Path.home() / '.local' / 'state' / 'titlovi' / 'token.json'
        try:
            config = json.loads(self.config_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            config = {}
        if not isinstance(config, dict):
            raise ValueError(f'Neispravna podešavanja u {self.config_path}')
        self.config = config
        key = os.getenv('OPENSUBTITLES_API_KEY') or config.get('api_key') or secret('OpenSubtitles API ključ')
        self.user = (os.getenv('OPENSUBTITLES_USERNAME') or config.get('username') or input('Korisničko ime: ')).strip()
        self.headers = {'Api-Key': key.strip(), 'User-Agent': USER_AGENT,
                        'Accept': 'application/json', 'Content-Type': 'application/json'}
        self.last = 0
        self.cached = self.load_token()
        if not self.cached:
            self.login()

    def token_owner(self):
        return hashlib.sha256(f"{self.user}\0{self.headers['Api-Key']}".encode()).hexdigest()

    def load_token(self):
        """Token iz prethodne prijave (važi 24 h), da se ne prijavljujemo pri svakoj pretrazi."""
        try:
            data = json.loads(self.token_path.read_text(encoding='utf-8'))
            if (data.get('owner') != self.token_owner()
                    or not 0 <= time.time() - float(data.get('time', 0)) < TOKEN_LIFETIME):
                return False
            self.use_token(str(data['token']), data.get('base_url'))
            return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def use_token(self, token, host):
        self.headers['Authorization'] = 'Bearer ' + token
        if re.fullmatch(r'[a-z0-9-]+\.opensubtitles\.com', host or ''):
            self.base = 'https://' + host + '/api/v1/'

    def save_token(self, token, host):
        try:
            self.token_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.token_path.with_name(self.token_path.name + '.tmp')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as out:
                json.dump({'owner': self.token_owner(), 'time': time.time(), 'token': token,
                           'base_url': host}, out)
            os.replace(tmp, self.token_path)
        except OSError as exc:
            report('  Token nije sačuvan:', exc, file=sys.stderr)

    def login(self):
        config = self.config
        user = self.user
        env_password = os.getenv('OPENSUBTITLES_PASSWORD')
        stored = config.get('password') if user == config.get('username') else None
        password = env_password or stored
        remember = not password and user == config.get('username')
        if not password:
            password = secret('Lozinka (posle prijave čuvam je kao običan tekst)' if remember else 'Lozinka')
        report('  Prijavljujem se na OpenSubtitles…', flush=True)
        self.headers.pop('Authorization', None)
        self.base = 'https://api.opensubtitles.com/api/v1/'
        try:
            login = self.call('login', {'username': user, 'password': password})
        except HTTPError as exc:
            if exc.code != 401 or env_password or not stored:
                raise
            password = secret('Prijava nije uspela. Unesi novu lozinku za čuvanje')
            login = self.call('login', {'username': user, 'password': password})
            remember = True
        if remember:
            try:
                save_password(self.config_path, config, password)
                report('  Lozinka je sačuvana u', self.config_path)
            except OSError as exc:
                report('  Lozinka nije sačuvana:', exc, file=sys.stderr)
        self.use_token(login['token'], login.get('base_url', ''))
        self.save_token(login['token'], login.get('base_url', ''))
        self.cached = False

    def call(self, route, body=None):
        try:
            return self.request(route, body)
        except HTTPError as exc:
            # Sačuvani token je možda istekao ili poništen: jednom se prijavi ponovo.
            if exc.code != 401 or route == 'login' or not self.cached:
                raise
            exc.close()
            self.token_path.unlink(missing_ok=True)
            self.login()
            return self.request(route, body)

    def request(self, route, body=None):
        time.sleep(max(0, self.last + 1.05 - time.monotonic()))
        self.last = time.monotonic()
        req = Request(self.base + route, json.dumps(body).encode() if body else None, self.headers)
        with open_with_retry(req, timeout=30) as response:
            return json.load(response)


FFPROBE = shutil.which('ffprobe') or '/usr/bin/ffprobe'
STANDARD_FPS = (23.976, 24.0, 25.0, 29.97, 30.0, 50.0, 59.94, 60.0)
# Izdanja čija se brzina razlikuje samo zbog PAL ubrzanja: titl se ispravlja preračunavanjem vremena.
SPEED_FAMILY = (23.976, 24.0, 25.0)


def normal_fps(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if not 1 < value < 1000:
        return None
    return min(STANDARD_FPS, key=lambda f: abs(f - value)) if any(
        abs(f - value) < 0.05 for f in STANDARD_FPS) else value


def same_fps(a, b):
    return abs(a - b) < 0.01


def fixable_fps(a, b):
    return a in SPEED_FAMILY and b in SPEED_FAMILY


LANGUAGE_CODES = {'hr': 'hr', 'hrv': 'hr', 'scr': 'hr', 'cro': 'hr',
                  'sr': 'sr', 'srp': 'sr', 'scc': 'sr', 'bs': 'bs', 'bos': 'bs',
                  'en': 'en', 'eng': 'en'}


def probe(path):
    """FPS, trajanje i jezici ugrađenih titlova (bez forced) preko ffprobe-a."""
    try:
        info = path.stat()
        return _probe(str(path), info.st_size, info.st_mtime_ns)
    except OSError:
        return None, None, frozenset()


@functools.lru_cache(maxsize=128)
def _probe(path, size, mtime):
    try:
        out = subprocess.run(
            [FFPROBE, '-v', 'error',
             '-show_entries', 'stream=codec_type,avg_frame_rate,r_frame_rate:stream_tags=language'
             ':stream_disposition=forced:format=duration',
             '-of', 'json', path],
            capture_output=True, timeout=60, check=True).stdout
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, None, frozenset()
    fps = None
    languages = set()
    for stream in data.get('streams') or []:
        kind = stream.get('codec_type')
        if kind == 'video' and fps is None:
            for key in ('avg_frame_rate', 'r_frame_rate'):
                num, _, den = str(stream.get(key) or '').partition('/')
                try:
                    fps = normal_fps(float(num) / float(den or 1))
                except (ValueError, ZeroDivisionError):
                    fps = None
                if fps:
                    break
        elif kind == 'subtitle' and not (stream.get('disposition') or {}).get('forced'):
            code = LANGUAGE_CODES.get(str((stream.get('tags') or {}).get('language', '')).lower())
            if code:
                languages.add(code)
    try:
        duration = float((data.get('format') or {}).get('duration'))
    except (TypeError, ValueError):
        duration = None
    return fps, (duration if duration and duration > 0 else None), frozenset(languages)


def video_info(path):
    """(fps, trajanje u sekundama); (None, None) ako ffprobe nije dostupan."""
    return probe(path)[:2]


def search_languages(path, languages=LANGS):
    """Jezici koje vredi tražiti i prvi jezik koji video već ima ugrađen (ili None).

    Traže se samo jezici ispred ugrađenog: ugrađen hrvatski znači da ništa ne treba,
    ugrađen engleski znači da se traže samo hr/sr/bs.
    """
    embedded = probe(path)[2]
    for index, lang in enumerate(languages):
        if lang in embedded:
            return tuple(languages[:index]), lang
    return tuple(languages), None


RELEASE_ALIASES = {'brrip': 'bluray', 'bdrip': 'bluray', 'bluray': 'bluray', 'blu': 'bluray',
                   'webrip': 'web', 'webdl': 'web', 'web': 'web'}


def release_tokens(value):
    tokens = re.findall(r'[a-z0-9]+', str(value).lower())
    return {RELEASE_ALIASES.get(token, token) for token in tokens if token not in ('dl', 'ray')}


def release_score(path, release, query):
    ignored = release_tokens(query) | {m for m in re.findall(r'(?:19|20)\d\d', path.stem)}
    return len((release_tokens(path.stem) & release_tokens(release or '')) - ignored)


SRT_TIMES = re.compile(rb'(\d+):(\d\d):(\d\d)[,.](\d{1,3})(\s*-->\s*)(\d+):(\d\d):(\d\d)[,.](\d{1,3})')
TIMING_SLACK = 10
# Reklame i potpisi prevodioca ne pripadaju filmu: često su stavljeni posle kraja videa,
# pa se ne računaju pri proveri dužine titla.
CREDIT_CUE = re.compile(
    r'opensub|open\s*subtitles|osdb|addic7ed|podnapisi|titlovi\.com|subtitles?\s+(?:by|from)|'
    r'sync|ripped\s+by|corrected\s+by|translated\s+by|transcript|advertise|support\s+us|'
    r'www\.|https?:|\.(?:com|org|net|rs|hr|ba|me)\b|'
    r'titl|prevod|preve[ol]|prijevod|obrad|korekcij|uskladi|prilagodi|'
    r'титл|превод|превео|превела|обрад',
    re.IGNORECASE)


def _seconds(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, b'0')) / 1000


def _stamp(value):
    total = max(0, round(value * 1000))
    h, rest = divmod(total, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'.encode()


def last_dialogue(data):
    """Kraj poslednje replike koja nije reklama ili potpis prevodioca."""
    matches = list(SRT_TIMES.finditer(data))
    ends = []
    for index, match in enumerate(matches):
        text = data[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(data)]
        if not CREDIT_CUE.search(text.decode('utf-8', errors='ignore')):
            ends.append(_seconds(*match.group(6, 7, 8, 9)))
    return max(ends) if ends else None


def timing_factor(last, video_fps, duration, subtitle_fps=None):
    """Faktor kojim se množe vremena titla, ili None ako ispravka nije potrebna ili moguća."""
    subtitle_fps = normal_fps(subtitle_fps)
    if subtitle_fps and not same_fps(subtitle_fps, video_fps):
        if not fixable_fps(subtitle_fps, video_fps):
            return None
        factor = subtitle_fps / video_fps
        return factor if last * factor <= duration + TIMING_SLACK else None
    if last <= duration + TIMING_SLACK or video_fps not in SPEED_FAMILY:
        return None
    for fps in SPEED_FAMILY:
        factor = fps / video_fps
        if factor < 1 and last * factor <= duration + TIMING_SLACK:
            return factor
    return None


def fit_timing(path, target, subtitle_fps=None, backup=False):
    """Usklađuje vremena titla sa videom kad je titl pravljen za drugi FPS (23,976/24/25)."""
    try:
        video_fps, duration = video_info(path)
        if not video_fps or not duration:
            return False
        data = target.read_bytes()
        last = last_dialogue(data)
        if last is None:
            return False
        if not isinstance(subtitle_fps, (int, float, str)):
            subtitle_fps = None
        factor = timing_factor(last, video_fps, duration, subtitle_fps)
        if factor is None:
            if last > duration + TIMING_SLACK:
                report(f'  Upozorenje: titl traje duže od videa ({last:.0f} s > {duration:.0f} s) '
                       'i ne mogu da ga uskladim.')
            return False
        fixed = SRT_TIMES.sub(lambda m: _stamp(_seconds(*m.group(1, 2, 3, 4)) * factor) + m.group(5)
                              + _stamp(_seconds(*m.group(6, 7, 8, 9)) * factor), data)
        if backup:
            ends = [end for _, end in cue_times(data)]
            keep_original(path, target, max(ends, default=last) * abs(factor - 1))
        tmp = target.with_name(target.name + '.tmp')
        tmp.write_bytes(fixed)
        os.replace(tmp, target)
        report(f'  Titl usklađen sa videom ({video_fps * factor:g} → {video_fps:g} fps): {target.name}')
        return True
    except OSError as exc:
        report('  Usklađivanje titla nije uspelo:', exc)
        return False



ORIGINAL_LANG = 'zh'
ORIGINAL_TAG = re.compile(r'[. _-]zh(?:[. _-]\d+)?$')
ORIGINAL_MIN_SHIFT = 2.0  # manja izmena ne vredi čuvanja originala
_kept = set()


def keep_original(path, target, shift):
    """Čuva original titla pod „kineskim“ jezikom: <video>.zh.srt, pa .zh.1.srt, .zh.2.srt…

    Plejer (npr. Jellyfin) ga tako nudi kao poseban titl, pa se može uporediti sa
    usklađenim. Čuva se jednom po pokretanju, pre prve izmene, i samo ako neka replika
    bude pomerena za više od 2 sekunde.
    """
    key = target.resolve()
    if shift <= ORIGINAL_MIN_SHIFT or key in _kept:
        return
    number = 0
    while True:
        backup = path.with_name(f'{path.stem}.{ORIGINAL_LANG}{f".{number}" if number else ""}.srt')
        if not backup.exists():
            break
        number += 1
    shutil.copy2(target, backup)
    _kept.add(key)


CONFIG_PATH = Path.home() / '.config' / 'titlovi' / 'config.json'


def setting(name, default=True):
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default
    return config.get(name, default) if isinstance(config, dict) else default


def alass_path():
    """Program alass: iz PATH-a ili iz instalacione fascikle (~/.local/lib/titlovi-cli/bin)."""
    candidates = [shutil.which('alass'), shutil.which('alass-cli'),
                  Path(__file__).resolve().parent.parent / 'bin' / 'alass']
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


SYNC_MIN_CUES = 20
SYNC_MAX_SHIFT = 600
SYNC_NOTICEABLE = 0.15
SYNC_TIMEOUT = 1800
SYNC_MAX_JUMPS = 8  # pouzdan rezultat ima samo nekoliko celina (npr. reklamni prekidi)
SYNC_MAX_SPREAD = 10  # sekundi između najmanjeg i najvećeg pomeraja; više od toga je po pravilu alass-ova greška

# Drugi pokušaj, jedan pomeraj za ceo titl. Kad alass promaši, promaši za desetine sekundi, pa se veruje samo malom.
SYNC_WHOLE_MAX_SHIFT = 10


def cue_times(data):
    return [(_seconds(*m.group(1, 2, 3, 4)), _seconds(*m.group(6, 7, 8, 9))) for m in SRT_TIMES.finditer(data)]


def sync_verdict(old, new, duration):
    """Pomeraji po replikama ako je rezultat usklađivanja verodostojan, inače None."""
    if len(old) != len(new) or len(new) < SYNC_MIN_CUES:
        return None
    shifts = [after[0] - before[0] for before, after in zip(old, new)]
    if max(abs(shift) for shift in shifts) > SYNC_MAX_SHIFT:
        return None
    if any(start < 0 for start, _ in new):
        return None
    if duration and max(end for _, end in new) > duration + TIMING_SLACK:
        return None
    if shift_jumps(shifts) > SYNC_MAX_JUMPS:
        return None
    if max(shifts) - min(shifts) > SYNC_MAX_SPREAD:
        return None
    return shifts


def shift_jumps(shifts):
    """Koliko puta se pomeraj između susednih replika promeni za više od sekunde."""
    return sum(1 for a, b in zip(shifts, shifts[1:]) if abs(b - a) > 1.0)


def describe_shifts(old, new):
    """Kratak opis promene: stalni pomeraj, promena brzine (FPS) ili pomeraj sa prelazima."""
    shifts = [after[0] - before[0] for before, after in zip(old, new)]
    ratios = sorted(after[0] / before[0] for before, after in zip(old, new) if before[0] > 60)
    if ratios:
        speed = ratios[len(ratios) // 2]
        if abs(speed - 1) > 0.001 and all(abs(after[0] - before[0] * speed) < 1.0
                                          for before, after in zip(old, new)):
            return f'promena brzine ×{speed:.4f}, kraj pomeren {shifts[-1]:+.1f} s'
    ordered = sorted(shifts)
    median = ordered[len(ordered) // 2]
    jumps = shift_jumps(shifts)
    text = f'pomeraj {median:+.1f} s'
    if ordered[-1] - ordered[0] > 1.0:
        text += f' (od {ordered[0]:+.1f} do {ordered[-1]:+.1f} s'
        text += f', {jumps} {"prelaz" if jumps == 1 else "prelaza"})' if jumps else ')'
    return text


def run_alass(tool, path, target, *options):
    """Titl usklađen alass-om (bajtovi) ili None uz upozorenje."""
    with tempfile.TemporaryDirectory(prefix='titlovi-sync-') as work:
        output = Path(work) / 'uskladjen.srt'
        result = subprocess.run([tool, '--disable-fps-guessing', *options, str(path), str(target), str(output)],
                                capture_output=True, timeout=SYNC_TIMEOUT,
                                preexec_fn=lambda: os.nice(10))
        if result.returncode != 0 or not output.is_file():
            detail = result.stderr.decode(errors='replace').strip().splitlines()
            report('  Upozorenje: usklađivanje po zvuku nije uspelo' + (f': {detail[-1][:200]}' if detail else '.'))
            return None
        return output.read_bytes()


def sync_audio(path, target, backup=False, measured=None):
    """Usklađuje titl sa govorom u videu pomoću programa alass.

    FPS ispravlja fit_timing, pa je alass-ovo pogađanje FPS-a isključeno: ono ume da
    titl sa ispravnom brzinom izlomi na desetine komada. Rezultat se prihvata samo ako je
    verodostojan (isti broj replika, razuman pomeraj, malo prelaza, sličan pomeraj
    svih delova, ne prelazi kraj videa). Inače se proba jedan pomeraj za ceo titl, a ako ni on
    nije verodostojan ili je veći od SYNC_WHOLE_MAX_SHIFT, titl ostaje kakav je.
    Vraća True ako je titl izmenjen.
    """
    tool = alass_path()
    if not tool:
        return False
    try:
        data = target.read_bytes()
        old = cue_times(data)
        if len(old) < SYNC_MIN_CUES:
            return False
        duration = video_info(path)[1]
        report(f'  Usklađujem titl po zvuku: {target.name}', flush=True)
        synced = run_alass(tool, path, target)
        if synced is None:
            return False
        shifts = sync_verdict(old, cue_times(synced), duration)
        if shifts is None:
            report('  Usklađivanje po delovima je nepouzdano; probam jedan pomeraj za ceo titl…', flush=True)
            synced = run_alass(tool, path, target, '--no-split')
            if synced is None:
                return False
            shifts = sync_verdict(old, cue_times(synced), duration)
            if shifts and max(abs(shift) for shift in shifts) > SYNC_WHOLE_MAX_SHIFT:
                shifts = None
            measured = None  # slabiji dokaz: nije dovoljan za automatsko preimenovanje videa
        if shifts is None:
            report(f'  Upozorenje: usklađivanje po zvuku dalo je nepouzdan rezultat; titl ostaje kakav je: {target.name}')
            return False
        if measured is not None:
            measured.append(max(abs(shift) for shift in shifts))
        if max(abs(shift) for shift in shifts) < SYNC_NOTICEABLE:
            report(f'  Titl je već usklađen sa govorom: {target.name}')
            return False
        if backup:
            keep_original(path, target, max(abs(shift) for shift in shifts))
        tmp = target.with_name(target.name + '.tmp')
        tmp.write_bytes(synced)
        os.replace(tmp, target)
        report(f'  Titl usklađen po zvuku ({describe_shifts(old, cue_times(synced))}): {target.name}')
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        report('  Upozorenje: usklađivanje po zvuku nije uspelo:', exc)
        return False


EPISODE = re.compile(r'\b(?:s\d{1,2}\s*e\d{1,3}|\d{1,2}x\d{1,3})\b', re.IGNORECASE)


def is_episode(path):
    return bool(EPISODE.search(re.sub(r'[._]+', ' ', path.stem)))


def friendly_name(path):
    """"Naziv (godina)" za film; None za epizode serija i nazive bez godine."""
    if is_episode(path):
        return None
    stem = re.sub(r'[._]+', ' ', path.stem).strip()
    stem = RELEASE_TAGS.split(stem)[0]
    match = last_year(stem, r'(?<!\d)(19[5-9]\d|20\d\d)(?!\d)')
    if not match:
        return None
    title = re.sub(r'\s+', ' ', stem[:match.start()]).strip(' -_.,()[]')
    if not title:
        return None
    # Veliko slovo samo na početku reči; .title() bi napravio "Markov'S".
    title = ' '.join(word[:1].upper() + word[1:] for word in title.split(' '))
    return f'{title} ({match.group(1)})'


FOLDER_TITLE = re.compile(r'.*\S \((19\d\d|20\d\d)\)')


def rename_target(path):
    """Novo ime videa: ime foldera ako je već „Naziv (godina)“ sa istom godinom, inače iz imena fajla."""
    name = friendly_name(path)
    if not name:
        return None
    folder = FOLDER_TITLE.fullmatch(path.parent.name)
    if folder and folder.group(1) == name[-5:-1]:
        return path.parent.name
    return name


PERFECT_SHIFT = 1.0  # najveći pomeraj (s) uz koji se titl smatra savršeno usklađenim


def friendly_rename(path, reason='titl tačno odgovara videu'):
    """Video i fajlove uz njega (titlove, .nfo…) preimenuje u „Naziv (godina)“.

    Poziva se samo kad je titl nađen po otisku fajla i provera po zvuku je potvrdila da se
    poklapa (pomeraj do 1 s): tada ime izdanja više ne treba za pretragu. Vraća novu putanju.
    """
    name = rename_target(path)
    if not name or name == path.stem:
        return path
    prefix = path.stem + '.'
    moves = [(path, path.with_name(name + path.suffix))]
    moves += [(entry, entry.with_name(name + '.' + entry.name[len(prefix):]))
              for entry in sorted(path.parent.iterdir())
              if entry.name.startswith(prefix) and entry != path and entry.is_file() and not entry.is_symlink()]
    if any(new.exists() or new.is_symlink() for _, new in moves):
        report(f'  Ne preimenujem, „{name}“ već postoji: {path.name}')
        return path
    done = []
    try:
        for old, new in moves:
            old.rename(new)
            done.append((old, new))
    except OSError as exc:
        for old, new in reversed(done):
            try:
                new.rename(old)
            except OSError:
                pass
        report('  Upozorenje: preimenovanje nije uspelo:', exc)
        return path
    report(f'  Preimenovan u „{name}“ ({reason}): {path.name}')
    return moves[0][1]


def subtitle_files(path):
    """Svi .srt titlovi koji pripadaju videu (Film.srt, Film.hr.srt, Film.sr.forced.srt…)."""
    stem = path.stem.casefold()
    found = []
    for entry in sorted(path.parent.iterdir()):
        name = entry.name.casefold()
        if (name.endswith('.srt') and name.startswith(stem)
                and SUBTITLE_TAGS.fullmatch(name[len(stem):-4])
                and not ORIGINAL_TAG.search(name[len(stem):-4]) and entry.is_file()):
            found.append(entry)
    return found


def repair(path, target, subtitle_fps=None, backup=False):
    """FPS ispravka, pa usklađivanje po zvuku ako je uključeno.

    Vraća True ako je provera po zvuku potvrdila da titl odgovara videu (bez FPS
    ispravke i sa pomerajem do PERFECT_SHIFT).
    """
    refitted = fit_timing(path, target, subtitle_fps, backup=backup)
    measured = []
    if setting('audio_sync'):
        sync_audio(path, target, backup=backup, measured=measured)
    return not refitted and bool(measured) and measured[0] <= PERFECT_SHIFT


def finish(api, path, target, subtitle_fps):
    """Popravka posle preuzimanja; uz tačno poklapanje preimenuje video (i kasnije folder).

    Vraća putanju titla.
    """
    perfect = repair(path, target, subtitle_fps)
    if perfect and getattr(api, 'chosen_exact', False):
        renamed = friendly_rename(path)
        queue_folder_rename(renamed)
        if renamed != path:
            return renamed.with_name(renamed.stem + target.name[len(path.stem):])
    return target


_folder_renames = []


def protected_folders():
    """Folderi koji se nikad ne preimenuju: home, ~/Downloads i nadgledani folderi."""
    folders = [Path.home(), Path.home() / 'Downloads', Path('/')]
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
        folders += [Path(value).expanduser() for value in config.get('monitor_folders', [])]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    result = set()
    for folder in folders:
        try:
            result.add(folder.resolve())
        except (OSError, RuntimeError):
            pass
    return result


def is_movie_video(entry):
    return (entry.suffix[1:].lower() in VIDEO and not entry.name.casefold().startswith('sample.')
            and entry.is_file() and not entry.is_symlink())


def folder_rename_target(video):
    """Novo ime foldera filma („Naziv (godina)“) ili None ako folder ne treba ili ne sme da se dira.

    Folder se preimenuje samo ako mu ime već sadrži godinu filma, ako je u njemu tačno
    jedan video (bez videa u podfolderima) i ako nije home, ~/Downloads ni nadgledani folder.
    """
    name = rename_target(video)
    folder = video.parent
    if not name or folder.name == name or name[-5:-1] not in folder.name:
        return None
    try:
        if folder.resolve() in protected_folders():
            return None
        if sum(1 for entry in folder.iterdir() if is_movie_video(entry)) != 1:
            return None
        if any(is_movie_video(entry) for entry in folder.rglob('*') if entry.parent != folder):
            return None
    except OSError:
        return None
    return name


def queue_folder_rename(video):
    """Folder se preimenuje tek po završetku pretrage (rename_folders), da ne smeta obilasku."""
    if folder_rename_target(video):
        _folder_renames.append(video)


def rename_folders():
    """Preimenuje foldere filmova zakazane tokom ovog pokretanja. Vraća broj preimenovanih."""
    done = 0
    while _folder_renames:
        video = _folder_renames.pop(0)
        name = video.exists() and folder_rename_target(video)
        if not name:
            continue
        old = video.parent
        new = old.with_name(name)
        if new.exists() or new.is_symlink():
            report(f'Ne preimenujem folder, „{name}“ već postoji: {old}')
            continue
        try:
            old.rename(new)
        except OSError as exc:
            report('Upozorenje: preimenovanje foldera nije uspelo:', exc)
            continue
        done += 1
        report(f'Folder preimenovan u „{name}“: {old}')
    return done


ANY_LANGUAGE = '*'  # u choose(): najviše puta preuzet titl, ma koji da je jezik


def choose(api, path, languages):
    params = search_params(path)
    if not ('query' in params or 'moviehash' in params):
        return
    video_fps = video_info(path)[0]
    api.chosen_fps = None
    api.chosen_exact = False
    for lang in languages:
        report(f"  Tražim [{'bilo koji jezik' if lang == ANY_LANGUAGE else lang}] {params.get('query', '')} {params.get('year', '')}…", flush=True)
        page = 1
        args = dict(params, languages=lang)
        if 'imdb_id' in params:
            args = dict(imdb_id=params['imdb_id'], languages=lang)
            if 'moviehash' in params:
                args['moviehash'] = params['moviehash']
        elif 'parent_imdb_id' in params:
            args.pop('query', None)  # serija se na serveru često vodi pod drugim (engleskim) nazivom
        if lang == ANY_LANGUAGE:
            del args['languages']
            args.update(order_by='download_count', order_direction='desc')
            if len(args.keys() & {'query', 'imdb_id', 'parent_imdb_id'}):
                args.pop('moviehash', None)
        while True:
            if page > 1:
                args['page'] = page
            result = api.call('subtitles?' + urlencode(sorted(args.items())))
            candidates = []
            for row in result['data']:
                item = row['attributes']
                files = item.get('files') or []
                language = item.get('language')
                if not language or lang not in (language, ANY_LANGUAGE) or len(files) != 1:
                    continue
                # Samo strani delovi dijaloga ili mašinski prevod nisu upotrebljiv titl.
                if item.get('foreign_parts_only') or item.get('machine_translated') or item.get('ai_translated'):
                    continue
                exact = bool(item.get('moviehash_match'))
                if not exact and 'query' not in params:
                    continue
                features = item.get('feature_details') or {}
                if 'episode_number' in params and not exact:
                    parent = features.get('parent_title')
                    same_series = ('parent_imdb_id' in params
                                   and str(features.get('parent_imdb_id') or '') == params['parent_imdb_id'])
                    if parent and not same_series and not series_matches(params.get('query', ''), str(parent)):
                        continue
                if 'episode_number' not in params:
                    if features.get('feature_type') in ('Episode', 'TV Series') or features.get('episode_number'):
                        continue
                    imdb = str(features.get('imdb_id') or '').removeprefix('tt').lstrip('0')
                    expected = params.get('imdb_id')
                    if expected and imdb and imdb != expected:
                        continue
                    titles = [features.get(k) for k in ('title', 'original_title') if features.get(k)]
                    if not (expected and imdb == expected):
                        if (titles or expected) and not any(title_key(n) == title_key(params.get('query', '')) for n in titles):
                            continue
                if any(str(features[k]) != str(params[k])
                                     for k in ('season_number', 'episode_number', 'year')
                                     if k in params and features.get(k) is not None):
                    continue
                subtitle_fps = normal_fps(item.get('fps'))
                fps_rank = 1
                if video_fps and subtitle_fps:
                    if same_fps(video_fps, subtitle_fps):
                        fps_rank = 2
                    elif fixable_fps(video_fps, subtitle_fps):
                        fps_rank = 0
                    elif not exact:
                        continue
                candidates.append((exact, fps_rank, release_score(path, item.get('release'), params.get('query', '')),
                                   not item.get('hearing_impaired'), bool(item.get('from_trusted')),
                                   item.get('download_count') or 0, files[0]['file_id'], subtitle_fps, language))
            if candidates:
                best = max(candidates, key=lambda c: c[5] if lang == ANY_LANGUAGE else c[:7])
                api.chosen_fps = best[7]
                api.chosen_exact = best[0]
                return best[8], best[6]
            if page >= int(result.get('total_pages') or 1):
                if 'moviehash' in args and args.keys() & {'query', 'imdb_id', 'parent_imdb_id'}:
                    report('  Ponavljam pretragu bez otiska fajla…', flush=True)
                    del args['moviehash']
                    args.pop('page', None)
                    page = 1
                    continue
                if 'parent_imdb_id' in args:
                    report('  Ponavljam pretragu po nazivu…', flush=True)
                    del args['parent_imdb_id']
                    args.pop('page', None)
                    args['query'] = params['query']
                    page = 1
                    continue
                break
            page += 1


def http_message(exc):
    quota = ''
    stage = getattr(exc, 'stage', 'OpenSubtitles API')
    reason = {401: 'Proveri prijavu', 403: 'Pristup odbijen', 406: 'Proveri kvotu preuzimanja',
              429: 'Previše zahteva'}.get(exc.code, exc.reason)
    try:
        payload = json.loads(exc.read(8192))
        if isinstance(payload, dict):
            exc.reset_utc = payload.get('reset_time_utc')
        quota = quota_status(payload)
        detail = payload.get('message') if isinstance(payload, dict) else None
        if isinstance(detail, str) and detail.strip():
            reason = re.sub(r'https?://\S+|[A-Za-z0-9_-]{24,}', '[skriveno]', ' '.join(detail.split()))[:240]
    except (OSError, ValueError):
        pass
    exc.close()
    return f'{stage} — HTTP {exc.code} {reason}' + (f' · {quota}' if quota else '')


LANGUAGE_ENCODINGS = {
    **dict.fromkeys(('fr', 'es', 'it', 'de', 'nl', 'pt-pt', 'pt-br', 'sv', 'da', 'no', 'fi', 'ca'), 'cp1252'),
    **dict.fromkeys(('ru', 'uk', 'bg', 'mk'), 'cp1251'), **dict.fromkeys(('ar', 'fa'), 'cp1256'),
    'el': 'cp1253', 'tr': 'cp1254', 'he': 'cp1255', 'zh-cn': 'gb18030', 'zh-tw': 'big5', 'ja': 'cp932', 'ko': 'cp949'}


def to_utf8(data, lang=None):
    """Vraća (UTF-8 bajtovi, izvorna kodna strana ili None ako je već bio UTF-8).

    Za jezike iz LANGUAGE_ENCODINGS kodna strana se zna; inače se pogađa između cp1250 i cp1251.
    """
    for bom, encoding in ((b'\xff\xfe', 'utf-16-le'), (b'\xfe\xff', 'utf-16-be')):
        if data.startswith(bom):
            try:
                return data[len(bom):].decode(encoding).encode('utf-8'), encoding.upper()
            except UnicodeDecodeError:
                return data, None
    try:
        data.decode('utf-8')
        return data, None
    except UnicodeDecodeError:
        pass
    encoding = LANGUAGE_ENCODINGS.get((lang or '').casefold())
    if encoding:
        return data.decode(encoding, errors='replace').encode('utf-8'), encoding.upper()
    cyrillic = data.decode('cp1251', errors='replace')
    # U latiničnom tekstu preovlađuju ASCII slova, a u ćiriličnom (cp1251) gotovo ih nema.
    cyrillic_letters = sum('\u0400' <= c <= '\u04ff' for c in cyrillic)
    ascii_letters = sum(c.isascii() and c.isalpha() for c in cyrillic)
    encoding = 'cp1251' if cyrillic_letters > ascii_letters else 'cp1250'
    return data.decode(encoding, errors='replace').encode('utf-8'), encoding.upper()


def download(api, file_id, target, lang=None):
    try:
        data = api.call('download', {'file_id': file_id, 'sub_format': 'srt'})
        status = quota_status(data)
        api.quota_after_download = status
        api.reset_utc = data.get('reset_time_utc')
        api.exhausted = str(data.get('remaining')) in ('0', '-1')
        link = data['link']
    except HTTPError as exc:
        exc.stage = 'Zahtev za link (POST /download)'
        raise
    if urlsplit(link).scheme != 'https':
        raise ValueError('Neispravan link za preuzimanje')
    request = Request(link, headers={'User-Agent': USER_AGENT})
    try:
        with open_with_retry(request, timeout=45) as response:
            data = response.read(10_000_001)
    except HTTPError as exc:
        exc.stage = 'Preuzimanje SRT fajla (GET)'
        raise
    if len(data) > 10_000_000:
        raise ValueError('Odgovor nije ispravan SRT titl')
    data, encoding = to_utf8(data, lang)
    if not re.search(rb'\d+:\d\d:\d\d[,.]\d+\s*-->', data):
        raise ValueError('Odgovor nije ispravan SRT titl')
    if encoding:
        report(f'  Kodna strana {encoding} pretvorena u UTF-8: {target.name}')
    with target.open('xb') as output:
        try:
            output.write(data)
            output.flush()
        except OSError:
            target.unlink()
            raise


SUBTITLE_EXTENSIONS = {'.srt', '.ass', '.ssa', '.sub', '.idx', '.vtt', '.sup', '.smi', '.sami', '.sbv', '.ttml'}
SUBTITLE_TAGS = re.compile(r'(?:[. _-]+(?:[a-z]{2,3}|forced|default|full|normal|foreign|latin|latn|cyrillic|cyrl|hrvatski|srpski|bosanski|english|419))*')


def existing_subtitle(path):
    stem = path.stem.casefold()
    for entry in path.parent.iterdir():
        if entry.suffix.casefold() not in SUBTITLE_EXTENSIONS:
            continue
        name = entry.stem.casefold()
        if (name.startswith(stem) and SUBTITLE_TAGS.fullmatch(name[len(stem):])
                and not ORIGINAL_TAG.search(name[len(stem):]) and entry.is_file()):
            return entry
    return None


AI_SUFFIX = '.sr.ai.srt'
FOREIGN_TAGS = {'en', 'eng', 'english', 'fr', 'fra', 'fre', 'es', 'spa', 'esp', 'ru', 'rus', 'it', 'ita'}


def ai_subtitle(path):
    """AI prevod pored videa, ako je to jedini titl na našim jezicima; inače None."""
    ai = path.with_name(path.stem + AI_SUFFIX)
    if ai.is_symlink() or not ai.is_file():
        return None
    stem = path.stem.casefold()
    for entry in path.parent.iterdir():
        name = entry.stem.casefold()
        if entry == ai or entry.suffix.casefold() not in SUBTITLE_EXTENSIONS or not name.startswith(stem):
            continue
        tags = name[len(stem):]
        if (SUBTITLE_TAGS.fullmatch(tags) and not ORIGINAL_TAG.search(tags)
                and not set(re.split(r'[. _-]+', tags)) & FOREIGN_TAGS):
            return None
    return ai


def replace_ai(api, path):
    """Traži pravi hr/sr/bs titl za video sa AI prevodom; vraća putanju novog titla ili None.

    AI prevod se ne briše, već dobija nastavak .bak, da ga plejer ne nudi.
    """
    ai = ai_subtitle(path)
    match = ai and choose(api, path, [lang for lang in LANGS if lang != 'en'])
    if not match:
        return None
    lang, file_id = match
    target = path.with_name(f'{path.stem}.{lang}.srt')
    download(api, file_id, target)
    ai.replace(ai.with_name(ai.name + '.bak'))
    target = finish(api, path, target, getattr(api, 'chosen_fps', None))
    report(f'Sačuvan: {target} (umesto AI prevoda)')
    return target


MARK = 'Titlovi nisu pronadjeni.txt'


STOP_MARK_PATTERN = re.compile(r'ne.*titl', re.IGNORECASE)


def is_stop_marker(name):
    return bool(STOP_MARK_PATTERN.search(name))


def blocked(folder):
    for base in (folder.absolute(), folder.resolve()):
        for parent in (base, *base.parents):
            try:
                if any(is_stop_marker(entry.name) and entry.is_file()
                       for entry in parent.iterdir()):
                    return True
            except OSError:
                continue
    return False


def video_folders(folder, onerror):
    if blocked(folder):
        return
    for root, dirs, files in os.walk(folder, onerror=onerror):
        if any(is_stop_marker(name) for name in files):
            dirs.clear()
            continue
        dirs.sort()
        yield root, files


RETRY_INTERVAL = 7 * 86400
RETRY_LIFETIME = 183 * 86400


def retry_record(path):
    """Zapis o neuspešnoj pretrazi za ovaj video; None ako zapisa nema.

    Vraća False ako oznaka nije u formatu koji program pravi (stara ili ručno napravljena),
    jer takva oznaka trajno važi za ceo folder.
    """
    marker = path.parent / MARK
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not (isinstance(data, dict) and data.get('version') == 1 and isinstance(data.get('items'), dict)):
        return False
    record = data['items'].get(path.name)
    return record if isinstance(record, dict) else None


def marked(path):
    """Da li je pretraga za ovaj video trenutno pauzirana oznakom "Titlovi nisu pronadjeni.txt".

    Oznaka važi samo za video koji je u njoj zapisan; ostali video fajlovi u istom folderu
    pretražuju se normalno.
    """
    marker = path.parent / MARK
    if not marker.exists():
        return False
    record = retry_record(path)
    if record is False:
        return True
    if not record:
        return False
    now = time.time()
    try:
        return (now - float(record.get('first', now)) >= RETRY_LIFETIME
                or now - float(record.get('last', now)) < RETRY_INTERVAL)
    except (TypeError, ValueError):
        return True


def mark(path):
    marker = path.parent / MARK
    try:
        data = json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {'version': 1, 'items': {}}
        if data.get('version') != 1 or not isinstance(data.get('items'), dict):
            return
    except (OSError, ValueError):
        return
    now = time.time()
    previous = data['items'].get(path.name)
    first = float(previous.get('first', now)) if isinstance(previous, dict) else now
    data['items'][path.name] = {'first': first, 'last': now}
    tmp = marker.with_name(marker.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.chmod(tmp, 0o600)
    os.replace(tmp, marker)


class HelpFormatter(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix='upotreba: ')


def main():
    parser = argparse.ArgumentParser(
        prog='titlovi', add_help=False, formatter_class=HelpFormatter,
        usage='titlovi [opcije] /putanja/do/foldera\n          titlovi --pomoc',
        description='Preuzima jedan titl po videu iz foldera i podfoldera (hr → sr → bs → en). '
                    'Preskače video sa postojećim titlom, sample.* i fajlove manje od 100 MB.',
        epilog='''primeri:
  titlovi ~/Downloads                         preuzmi titlove koji nedostaju
  titlovi --list ~/Downloads                  samo nabroj video fajlove
  titlovi --dry-run ~/Downloads               pretraži, ali ne preuzimaj
  titlovi --sync ~/Filmovi                    uskladi postojeće titlove (FPS i govor)
  titlovi --fix-naming ~/Filmovi              preimenuj video sa titlom u „Naziv (godina)“
  titlovi --fix-naming --dry-run ~/Filmovi    samo prikaži šta bi se preimenovalo
  titlovi --translate ~/Filmovi/Film          AI prevod stranog titla na srpski (samo ručno)
  titlovi --pomoc                             ova pomoć

podešavanja i monitor:
  ./install.sh (u folderu repozitorijuma)             promeni nalog, foldere i podešavanja
  systemctl --user list-timers titlovi-monitor.timer  kad kreće sledeća provera
  tail -f ~/.titlovi-cli.log                          prati log''')
    parser._positionals.title = 'argumenti'
    parser._optionals.title = 'opcije'
    parser.add_argument('folder', type=Path, help='folder sa video fajlovima (pretražuju se i podfolderi)')
    parser.add_argument('--pomoc', '-h', '--help', action='help', help='prikaži ovu pomoć')
    parser.add_argument('--list', action='store_true', help='samo prikaži video fajlove bez prijave')
    parser.add_argument('--dry-run', action='store_true', help='pretraži OpenSubtitles bez preuzimanja')
    parser.add_argument('--sync', action='store_true',
                        help='ne traži nove titlove, već uskladi postojeće .srt titlove sa videom '
                             '(FPS i govor); original ostaje kao <video>.zh.srt')
    parser.add_argument('--fix-naming', action='store_true',
                        help='ne traži titlove, već svaki film koji ima titl preimenuj u „Naziv (godina)“ '
                             'zajedno sa titlovima i .nfo fajlom (epizode se ne diraju)')
    parser.add_argument('--translate', '--prevedi', action='store_true',
                        help='AI prevod engleskog titla (ako ga nema: fr, es, ru, it, pa bilo koji) na srpski '
                             'preko Claude Code-a (tvoja pretplata), '
                             'samo za video bez titla na hr/sr/bs; prevod se čuva kao <video>.sr.ai.srt')
    args = parser.parse_args()
    if not args.folder.is_dir():
        parser.error('Unesi postojeći folder')
    if (sum((args.list, args.dry_run, args.sync, args.fix_naming, args.translate)) > 1
            and not (args.dry_run and args.fix_naming)):
        parser.error('--list, --dry-run, --sync, --fix-naming i --translate ne mogu zajedno '
                     '(osim --fix-naming --dry-run)')
    translator = None
    if args.translate:
        import translate as translator
        if not translator.claude_path():
            parser.exit(1, 'titlovi: za --translate je potreban Claude Code (komanda claude).\n')
    translated = renamed = 0
    api = None
    errors = []
    count = saved = missing = pending = 0
    stopped = False
    for root, files in video_folders(args.folder, errors.append):
        for name in sorted(files):
            path = Path(root) / name
            if path.suffix[1:].lower() not in VIDEO or path.is_symlink():
                continue
            if name.casefold().startswith('sample.'):
                continue
            try:
                if path.stat().st_size < MIN_VIDEO_BYTES:
                    continue
            except OSError as exc:
                errors.append(exc)
                continue
            count += 1
            if not stopped:
                report(path, flush=True)
            if args.list:
                continue
            if args.fix_naming:
                if not existing_subtitle(path):
                    report('  Nema titla, ne preimenujem.')
                elif rename_target(path) is None:
                    report('  Ne mogu da odredim „Naziv (godina)“ (epizoda ili ime bez godine).')
                else:
                    folder_name = folder_rename_target(path)
                    files_ok = rename_target(path) == path.stem
                    if files_ok and not folder_name:
                        report('  Ime je već sređeno.')
                        continue
                    if args.dry_run:
                        if not files_ok:
                            report(f'  Biće preimenovan u „{rename_target(path)}“.')
                        if folder_name:
                            report(f'  Folder će biti preimenovan u „{folder_name}“.')
                        renamed += 1
                        continue
                    if not files_ok:
                        new_path = friendly_rename(path, reason='ručno')
                        if new_path == path:
                            continue
                        path = new_path
                    if folder_name:
                        queue_folder_rename(path)
                    renamed += 1
                continue
            if args.sync:
                if not alass_path():
                    report('  alass nije instaliran: ispravljam samo FPS.')
                for subtitle in subtitle_files(path):
                    fit_timing(path, subtitle, backup=True)
                    sync_audio(path, subtitle, backup=True)
                continue
            try:
                if translator:
                    if stopped:
                        pending += 1
                        continue
                    if api is None:
                        api = API()
                    try:
                        result = translator.translate_video(path, lambda: api)
                    except translator.TranslationError as exc:
                        errors.append(f'{path} — AI prevod: {exc}')
                        stopped = stopped or exc.fatal
                        continue
                    translated += result == 'preveden'
                    saved += result == 'preuzet'
                    continue
                subtitle = existing_subtitle(path)
                if subtitle and ai_subtitle(path) and not stopped and not (api is not None and api.exhausted is True):
                    report('  Postoji samo AI prevod; tražim pravi titl.')
                    if api is None:
                        api = API()
                    if args.dry_run:
                        match = choose(api, path, [lang for lang in LANGS if lang != 'en'])
                        report(f'  Pronađen: {path.stem}.{match[0]}.srt' if match else '  Nema pravog titla.')
                    elif replace_ai(api, path):
                        saved += 1
                        if api.quota_after_download:
                            report('  Kvota posle preuzimanja:', api.quota_after_download)
                    else:
                        report('  Nema pravog titla; ostaje AI prevod.')
                    continue
                if subtitle:
                    if not stopped:
                        report('  Preskačem, titl već postoji:', subtitle.name)
                    continue
                languages, embedded = search_languages(path)
                if not languages:
                    if not stopped:
                        report(f'  Preskačem, video ima ugrađen titl [{embedded}].')
                    continue
                missing += 1
                if marked(path) or blocked(path.parent):
                    report('  Preskačem zbog oznake ili postojećeg titla.')
                    pending += 1
                    continue
                if stopped or (api is not None and api.exhausted is True):
                    if not stopped:
                        report('  Dnevna kvota je iscrpljena. Preostale fajlove samo brojim.')
                    stopped = True
                    pending += 1
                    continue
                if api is None:
                    api = API()
                match = choose(api, path, languages)
                if blocked(path.parent) or marked(path) or existing_subtitle(path):
                    continue
                if not match and embedded:
                    report(f'  Nema boljeg titla; ostaje ugrađen [{embedded}].')
                    missing -= 1
                    continue
                if not match:
                    if not args.dry_run:
                        mark(path)
                        report('  Napravljena oznaka:', path.parent / MARK)
                    report('  Nema titla.')
                    continue
                lang, file_id = match
                target = path.with_name(f'{path.stem}.{lang}.srt')
                if args.dry_run:
                    report('  Pronađen:', target.name)
                else:
                    report('  Preuzimam', target.name, flush=True)
                    download(api, file_id, target)
                    target = finish(api, path, target, getattr(api, 'chosen_fps', None))
                    saved += 1
                    missing -= 1
                    report('  Sačuvan:', target.name)
                    if api.quota_after_download:
                        report('  Kvota posle preuzimanja:', api.quota_after_download)
            except HTTPError as exc:
                errors.append(f'{path} — {http_message(exc)}')
                if api is None or exc.code in (401,403,406,429):
                    stopped = True
            except EOFError:
                errors.append('Nedostaju podaci za prijavu. Pokreni titlovi u interaktivnom terminalu.')
                stopped = True
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                errors.append(f'{path} — {exc}')
                if api is None:
                    stopped = True
    for error in errors:
        report(error, file=sys.stderr)
    rename_folders()
    if args.fix_naming:
        report(f'Pregledano: {count}, {"za preimenovanje" if args.dry_run else "preimenovano"}: {renamed}, '
               f'grešaka: {len(errors)}')
        return int(bool(errors))
    if args.translate:
        report(f'Pregledano: {count}, prevedeno: {translated}, preuzeto umesto prevoda: {saved}, '
               f'grešaka: {len(errors)}' + (f', neobrađeno: {pending}' if pending else ''))
        return int(bool(errors or pending))
    report(f'Pregledano: {count}, preuzeto: {saved}, grešaka: {len(errors)}')
    if not args.list:
        report(f'Bez titla: {missing}, od toga neobrađeno: {pending}')
    return int(bool(errors or pending))


if __name__ == '__main__':
    # translate.py radi `import titlovi`; bez ovoga bi dobio drugi primerak modula (bez loga
    # i sa zasebnim stanjem, npr. listom foldera za preimenovanje).
    sys.modules.setdefault('titlovi', sys.modules[__name__])
    _source = 'CLI'
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
