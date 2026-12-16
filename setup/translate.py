"""AI prevod engleskog titla na srpski (titlovi --translate), samo na ručni poziv.

Prevodi Claude Code (komanda `claude -p`) pod pretplatom korisnika, bez API ključa i
dodatnog plaćanja. Izvor je engleski titl pored videa, engleski titl ugrađen u video ili
engleski titl sa OpenSubtitles-a. Prevodi se samo tekst replika; vremena ostaju ista.
Prevod se čuva kao <video>.sr.ai.srt da bi se u plejeru videlo da je mašinski.
"""
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import titlovi as t

CHUNK = 150            # replika po pozivu
CONTEXT = 8            # prethodnih engleskih replika kao kontekst
WORKERS = 2            # istovremenih poziva
CALL_TIMEOUT = 900     # sekundi po pozivu

TARGET_LANGS = ('hr', 'sr', 'bs')
TARGET_TAGS = {'hr', 'hrv', 'scr', 'cro', 'sr', 'srp', 'scc', 'bs', 'bos', 'sh', 'hrvatski', 'srpski', 'bosanski'}
ENGLISH_TAGS = {'en', 'eng', 'english'}
TEXT_CODECS = {'subrip', 'srt', 'ass', 'ssa', 'mov_text', 'webvtt', 'text'}

SYSTEM = """Ti si profesionalni prevodilac filmskih titlova sa engleskog na srpski.
Pravila:
- Piši srpski, latinicom, ekavicom, prirodnim govornim jezikom kakav se čuje u filmu.
- Prevedi svaku repliku posebno i vrati tačno iste id-jeve; ne spajaj, ne deli i ne izostavljaj replike.
- Replika ima najviše 2 reda od po oko 42 znaka; prelom reda označi sa \\n.
- Zadrži oznake kao <i>…</i>, ♪ i crtice za dijalog („- “) na istim mestima.
- Imena ljudi i mesta ne prevodi. Psovke i žargon prevedi verno, bez ublažavanja.
- Opise zvukova za osobe oštećenog sluha (npr. [door creaks]) prevedi u istom obliku.
- Pazi na rod govornika i na persiranje (ti/Vi) prema kontekstu scene.
- Kontekst prethodnih replika služi samo za razumevanje; njega ne prevodi.
- Odgovori isključivo JSON-om po zadatoj šemi, bez ikakvog drugog teksta."""

SCHEMA = {
    'type': 'object',
    'properties': {'lines': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'integer'}, 'text': {'type': 'string'}},
        'required': ['id', 'text'], 'additionalProperties': False}}},
    'required': ['lines'], 'additionalProperties': False,
}

SRT_BLOCK = re.compile(r'(\d+)\s*\n(\d\d:\d\d:\d\d[,.]\d{3}\s*-->\s*\d\d:\d\d:\d\d[,.]\d{3})[^\n]*\n(.*?)(?=\n\s*\n|\Z)', re.S)
AD_CUE = re.compile(r'opensubtitles|www\.|https?://|subtitles?\s+(by|ripped|downloaded)|synch?(ed|ronized)?\s+(and\s+corrected\s+)?by'
                    r'|subscene|addic7ed|\byts\b|\byify\b', re.I)


class TranslationError(Exception):
    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal


def claude_path():
    return shutil.which('claude')


def parse_srt(text):
    """[(vreme, tekst)] iz SRT teksta."""
    text = text.replace('\r\n', '\n').replace('\r', '\n').lstrip('\ufeff')
    return [(m.group(2).strip(), m.group(3).strip()) for m in SRT_BLOCK.finditer(text + '\n')]


def write_srt(cues):
    return ''.join(f'{i}\n{when}\n{text}\n\n' for i, (when, text) in enumerate(cues, 1))


def subtitle_language(path, entry):
    """'target', 'en' ili None za .srt fajl pored videa (po oznaci jezika ili po sadržaju)."""
    tags = set(re.split(r'[. _-]+', entry.name[len(path.stem):-4].casefold())) - {''}
    if tags & TARGET_TAGS:
        return 'target'
    if tags & ENGLISH_TAGS:
        return 'en'
    if tags - {'forced', 'default', 'full', 'sdh', 'hi', 'cc'}:
        return None
    try:
        words = re.findall(r"[a-zčćžšđ']+", entry.read_bytes()[:200_000].decode('utf-8', 'ignore').casefold())
    except OSError:
        return None
    english = sum(w in {'the', 'you', 'and', 'what', 'is', 'it', 'to', 'of'} for w in words)
    local = sum(w in {'je', 'da', 'ne', 'što', 'šta', 'to', 'sam', 'si', 'se', 'li'} for w in words)
    if english > 2 * local and english > 20:
        return 'en'
    if local > 2 * english and local > 20:
        return 'target'
    return None


def local_subtitles(path):
    """(ima li titl na hr/sr/bs, engleski titl pored videa ili None)."""
    english = None
    for entry in t.subtitle_files(path):
        kind = subtitle_language(path, entry)
        if kind == 'target':
            return True, None
        if kind == 'en' and english is None:
            english = entry
    return False, english


def embedded_english(path):
    """Indeks ugrađenog engleskog tekstualnog titla (ne forced) ili None."""
    try:
        out = subprocess.run(
            [t.FFPROBE, '-v', 'error', '-select_streams', 's', '-show_entries',
             'stream=index,codec_name:stream_tags=language:stream_disposition=forced', '-of', 'json', str(path)],
            capture_output=True, timeout=60, check=True).stdout
        streams = json.loads(out).get('streams') or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    for stream in streams:
        language = str((stream.get('tags') or {}).get('language', '')).casefold()
        if (t.LANGUAGE_CODES.get(language) == 'en' and stream.get('codec_name') in TEXT_CODECS
                and not (stream.get('disposition') or {}).get('forced')):
            return stream.get('index')
    return None


def extract_embedded(path, index):
    """Izvlači ugrađeni titl u SRT tekst."""
    with tempfile.TemporaryDirectory(prefix='titlovi-en-') as work:
        out = Path(work) / 'en.srt'
        subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-i', str(path), '-map', f'0:{index}',
                        '-c:s', 'srt', '-f', 'srt', str(out)], capture_output=True, timeout=600, check=True)
        return out.read_text(encoding='utf-8', errors='replace')


def ask_claude(prompt):
    """Jedan poziv `claude -p` bez alata, MCP servera i čuvanja sesije; vraća rečnik po SCHEMA.

    ANTHROPIC_API_KEY se uklanja iz okruženja, da bi Claude Code koristio pretplatu,
    a ne API nalog koji se posebno plaća.
    """
    command = [claude_path() or 'claude', '-p', '--output-format', 'json', '--json-schema', json.dumps(SCHEMA),
               '--system-prompt', SYSTEM, '--tools', '', '--strict-mcp-config', '--no-session-persistence']
    model = t.setting('translate_model', None)
    if model:
        command += ['--model', str(model)]
    env = {key: value for key, value in os.environ.items()
           if key not in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN')}
    with tempfile.TemporaryDirectory(prefix='titlovi-prevod-') as work:
        try:
            result = subprocess.run(command, input=prompt, capture_output=True, text=True, cwd=work,
                                    env=env, timeout=CALL_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise TranslationError('Claude Code nije odgovorio na vreme') from exc
        except OSError as exc:
            raise TranslationError(f'ne mogu da pokrenem claude ({exc})', fatal=True) from exc
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise TranslationError('Claude Code: ' + (detail[-1][:200] if detail else f'izlazni kod {result.returncode}'),
                               fatal=True)
    if reply.get('is_error') or result.returncode != 0:
        message = str(reply.get('result') or reply.get('subtype') or 'greška')[:200]
        fatal = any(word in message.lower() for word in ('limit', 'login', 'auth', 'credit', 'quota'))
        raise TranslationError(f'Claude Code: {message}', fatal=fatal)
    data = reply.get('structured_output')
    if data is None:
        try:
            data = json.loads(reply.get('result') or '')
        except ValueError as exc:
            raise TranslationError('Claude Code nije vratio JSON prevod') from exc
    return data


def translate_chunk(title, cues, start):
    """Prevodi replike cues[start:start+CHUNK]; vraća listu prevedenih tekstova."""
    part = cues[start:start + CHUNK]
    context = [text for _, text in cues[max(0, start - CONTEXT):start]]
    prompt = (f'Film: {title}\n'
              f'Kontekst (prethodne replike, ne prevodi): {json.dumps(context, ensure_ascii=False)}\n'
              'Prevedi ove replike:\n'
              + json.dumps([{'id': start + i, 'text': text} for i, (_, text) in enumerate(part)], ensure_ascii=False))
    data = ask_claude(prompt)
    try:
        lines = {int(item['id']): str(item['text']) for item in data['lines']}
    except (KeyError, TypeError, ValueError) as exc:
        raise TranslationError(f'neispravan odgovor za replike {start + 1}–{start + len(part)}') from exc
    wanted = range(start, start + len(part))
    if not set(wanted) <= set(lines):
        raise TranslationError(f'odgovor nema sve replike {start + 1}–{start + len(part)}')
    return [lines[i].replace('\\n', '\n').strip() for i in wanted]


def translate_cues(title, cues):
    """Prevodi sve replike u delovima (po WORKERS istovremeno)."""
    starts = list(range(0, len(cues), CHUNK))
    texts = {}
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        jobs = {pool.submit(translate_chunk, title, cues, start): start for start in starts}
        try:
            for done, job in enumerate(concurrent.futures.as_completed(jobs), 1):
                texts[jobs[job]] = job.result()
                t.report(f'  Prevedeno delova: {done}/{len(starts)}', flush=True)
        except BaseException:
            for job in jobs:
                job.cancel()
            raise
    result = []
    for start in starts:
        result += texts[start]
    return [(when, text) for (when, _), text in zip(cues, result)]


def english_source(api_holder, path):
    """(SRT tekst, opis izvora) ili (None, razlog)."""
    _, english = local_subtitles(path)
    if english:
        return english.read_text(encoding='utf-8', errors='replace'), f'engleski titl {english.name}'
    index = embedded_english(path)
    if index is not None:
        return extract_embedded(path, index), 'engleski titl ugrađen u video'
    api = api_holder()
    match = t.choose(api, path, ['en'])
    if not match:
        return None, 'nema engleskog titla ni u videu ni na OpenSubtitles-u'
    target = path.with_name(f'{path.stem}.en.srt')
    t.download(api, match[1], target)
    t.repair(path, target, getattr(api, 'chosen_fps', None))
    return target.read_text(encoding='utf-8', errors='replace'), f'engleski titl sa OpenSubtitles-a ({target.name})'


def translate_video(path, api_holder):
    """Prevodi titl za jedan video. Vraća 'preveden', 'preskočen' ili 'preuzet'."""
    has_target, _ = local_subtitles(path)
    if has_target:
        t.report('  Već postoji titl na hr/sr/bs, ne prevodim.')
        return 'preskočen'
    if t.probe(path)[2] & set(TARGET_LANGS):
        t.report('  Video ima ugrađen titl na hr/sr/bs, ne prevodim.')
        return 'preskočen'
    api = api_holder()
    match = t.choose(api, path, list(TARGET_LANGS))
    if match:
        lang, file_id = match
        target = path.with_name(f'{path.stem}.{lang}.srt')
        t.report(f'  Na OpenSubtitles-u postoji titl [{lang}], preuzimam njega umesto prevoda.')
        t.download(api, file_id, target)
        target = t.finish(api, path, target, getattr(api, 'chosen_fps', None))
        t.report('Sačuvan:', target)
        return 'preuzet'
    source, origin = english_source(api_holder, path)
    if source is None:
        t.report(f'  Ne prevodim: {origin}.')
        return 'preskočen'
    cues = [(when, text) for when, text in parse_srt(source) if not AD_CUE.search(text)]
    if not cues:
        t.report(f'  Ne prevodim: {origin} je prazan ili neispravan.')
        return 'preskočen'
    title = t.rename_target(path) or path.stem
    t.report(f'  Prevodim {len(cues)} replika ({origin}) preko Claude Code-a…', flush=True)
    translated = translate_cues(title, cues)
    target = path.with_name(f'{path.stem}.sr.ai.srt')
    tmp = target.with_name(target.name + '.tmp')
    tmp.write_text(write_srt(translated), encoding='utf-8')
    tmp.replace(target)
    t.report(f'AI prevod sačuvan: {target}')
    return 'preveden'
