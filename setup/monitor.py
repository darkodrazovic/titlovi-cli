#!/usr/bin/env python3
import fcntl
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
import titlovi as t
from titlovi import MARK, mark, marked

CONFIG_FILE = Path.home() / '.config/titlovi/config.json'


def load_config():
    try:
        config = json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def monitor_roots(config):
    try:
        return tuple(Path(value).expanduser() for value in config.get(
            'monitor_folders', [str(Path.home() / 'Downloads')]))
    except (TypeError, ValueError):
        return (Path.home() / 'Downloads',)


CONFIG = load_config()
ROOTS = monitor_roots(CONFIG)
# Uređivanje foldera u ~/Downloads; isključuje se izborom u instaleru (organize_downloads: false).
ORGANIZE_DOWNLOADS = CONFIG.get('organize_downloads') is not False
STATE = Path.home() / '.local/state/titlovi'
RECHECK_MINUTES = 5



DOWNLOADS = Path.home() / 'Downloads'
MOVIES = Path.home() / 'Filmovi'
SUBTITLE_SUFFIXES = {'.srt', '.ass', '.ssa', '.sub', '.idx', '.vtt', '.sup', '.smi', '.sami', '.sbv', '.ttml'}


EPISODE = t.EPISODE
is_episode = t.is_episode
friendly_movie_folder = t.friendly_name


IMAGE_SUFFIXES = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.tif', '.tiff', '.heic', '.heif', '.avif'}
JUNK_SUFFIXES = IMAGE_SUFFIXES | {'.txt'}


def downloads_place(path):
    """Vraća (koren Downloads, roditeljski folder) ako je video unutar ~/Downloads, inače None."""
    if DOWNLOADS.is_symlink() or not DOWNLOADS.is_dir():
        return None
    root = DOWNLOADS.resolve()
    try:
        path.resolve(strict=True).relative_to(root)
        parent = path.parent.resolve(strict=True)
        parent.relative_to(root)
    except (OSError, ValueError):
        return None
    return root, parent


def clean_video_folder(folder):
    """Briše slike i .txt fajlove iz foldera filma; marker i stop-fajlove ne dira."""
    for entry in sorted(folder.iterdir()):
        name = entry.name
        if (entry.suffix.lower() not in JUNK_SUFFIXES or name == MARK
                or t.is_stop_marker(name) or entry.is_symlink() or not entry.is_file()):
            continue
        try:
            entry.unlink()
            t.report('Downloads: obrisan', entry)
        except OSError as exc:
            t.report('Downloads: ne mogu da obrišem', entry, exc)


def tidy_processed_downloads():
    """Čisti foldere filmova u ~/Downloads čiji video već ima titl ili oznaku (obrađeni ranije)."""
    if DOWNLOADS.is_symlink() or not DOWNLOADS.is_dir() or t.blocked(DOWNLOADS):
        return
    try:
        folders = sorted(entry for entry in DOWNLOADS.iterdir()
                         if entry.is_dir() and not entry.is_symlink())
    except OSError as exc:
        t.report('Downloads: ne mogu da pročitam folder:', exc)
        return
    for folder in folders:
        try:
            entries = list(folder.iterdir())
            if any(t.is_stop_marker(entry.name) and entry.is_file() for entry in entries):
                continue
            if not any(entry.suffix.lower() in JUNK_SUFFIXES and entry.name != MARK
                       and not entry.is_symlink() and entry.is_file() for entry in entries):
                continue
            for video in sorted(entries):
                if (video.suffix[1:].lower() in t.VIDEO and not video.name.lower().startswith('sample.')
                        and signature(video) and (friendly_movie_folder(video) or is_episode(video))
                        and (t.existing_subtitle(video) or marked(video))):
                    clean_video_folder(folder)
                    break
        except OSError as exc:
            t.report('Downloads: preskačem', folder, exc)


def organize_download(path):
    """Video u podfolderu ~/Downloads: preimenuje folder u "Naziv (godina)" i čisti ga.

    Video direktno u ~/Downloads ovde se ne dira; premešta ga move_to_movie_folder
    tek kad je titl pronađen ili kad video već ima ugrađen titl.
    """
    place = downloads_place(path)
    if not place:
        return path
    root, parent = place
    if parent == root or parent.parent != root:
        return path
    if is_episode(path):
        # Folder serije se ne preimenuje (u njemu su različite epizode), samo se čisti.
        try:
            clean_video_folder(parent)
        except OSError as exc:
            t.report('Downloads: čišćenje nije uspelo:', exc)
        return path
    folder_name = friendly_movie_folder(path)
    if not folder_name:
        return path
    folder = parent
    try:
        if parent.name != folder_name:
            target_dir = root / folder_name
            if target_dir.exists() or target_dir.is_symlink():
                t.report('Downloads: ciljni folder već postoji, ne menjam:', parent)
            else:
                os.rename(parent, target_dir)
                t.report('Downloads: preimenovan folder u', target_dir)
                folder = target_dir
        clean_video_folder(folder)
    except OSError as exc:
        t.report('Downloads: organizacija nije uspela:', exc)
    return folder / path.name


def move_to_movie_folder(path):
    """Video direktno u ~/Downloads: pravi folder "Naziv (godina)" i premešta video, titlove i NFO u njega."""
    place = downloads_place(path)
    if not place:
        return path
    root, parent = place
    if parent != root:
        return path
    folder_name = friendly_movie_folder(path)
    if not folder_name:
        return path
    target_dir = root / folder_name
    try:
        if target_dir.exists() or target_dir.is_symlink():
            t.report('Downloads: ciljni folder već postoji, ne premeštam:', target_dir)
            return path
        target_dir.mkdir()
        moved = []
        stem_prefix = path.stem + '.'
        related = [path]
        related.extend(
            sibling for sibling in path.parent.iterdir()
            if sibling.is_file() and sibling.name.startswith(stem_prefix)
            and (sibling.suffix.lower() in SUBTITLE_SUFFIXES or sibling.suffix.lower() == '.nfo')
        )
        try:
            for source in related:
                destination = target_dir / source.name
                os.rename(source, destination)
                moved.append((destination, source))
        except OSError:
            for destination, source in reversed(moved):
                try:
                    os.rename(destination, source)
                except OSError:
                    pass
            try:
                target_dir.rmdir()
            except OSError:
                pass
            raise
        t.report('Downloads: napravljen folder', target_dir)
        return target_dir / path.name
    except OSError as exc:
        t.report('Downloads: organizacija nije uspela:', exc)
        return path


def translated_folders():
    """Folderi filmova u ~/Downloads sa AI prevodom (titlovi --translate); video iz korena dobija folder."""
    for entry in sorted(DOWNLOADS.iterdir()):
        if entry.is_symlink() or entry.is_dir() and t.blocked(entry):
            continue
        for video in sorted(entry.iterdir()) if entry.is_dir() else [entry]:
            if t.is_movie_video(video) and t.ai_subtitle(video) and friendly_movie_folder(video) and idle(video):
                yield organize_download(move_to_movie_folder(video)).parent


def movable(folder, embedded):
    """Da li je folder direktno u ~/Downloads, sa imenom "Naziv (godina)" i filmom koji ima titl (i ugrađen)."""
    return (folder.is_dir() and not folder.is_symlink() and folder.parent.resolve() == DOWNLOADS.resolve()
            and bool(t.FOLDER_TITLE.fullmatch(folder.name))
            and any(t.is_movie_video(video) and t.rename_target(video) == folder.name
                    and (video.resolve() in embedded or t.existing_subtitle(video)) for video in folder.iterdir()))


def move_folder(folder):
    """Premešta folder u ~/Filmovi. Vraća razlog ako to sada nije moguće, inače None."""
    target = MOVIES / folder.name
    if not MOVIES.is_dir():
        return f'{MOVIES} ne postoji ili nije dostupan'
    if target.exists() or target.is_symlink():
        return f'već postoji {target}'
    if not all(idle(file) for file in folder.rglob('*') if file.is_file()):
        return 'fajl je zauzet'
    # ~/Filmovi može biti na drugom disku, gde move kopira: dok traje, folder ima skriveno ime,
    # pa se ispod pravog imena nikad ne vidi nedovršen film.
    partial = MOVIES / f'.{folder.name}.titlovi'
    if partial.exists():
        shutil.rmtree(partial)  # ostatak prekinutog kopiranja; izvor je i dalje ceo
    if folder.stat().st_dev == MOVIES.stat().st_dev:
        os.rename(folder, target)
    else:
        shutil.copytree(folder, partial, symlinks=True)
        os.rename(partial, target)
        shutil.rmtree(folder)
    t.report('Downloads: premešten folder u', target)
    return None


def move_finished(state):
    """Premešta u ~/Filmovi foldere sa preuzetim, prevedenim ili ugrađenim titlom; neuspele pamti za sledeću proveru."""
    old = state.get('to_move')
    pending = state['to_move'] = dict(old) if isinstance(old, dict) else {}
    if DOWNLOADS.is_symlink() or not DOWNLOADS.is_dir() or t.blocked(DOWNLOADS):
        return
    # Video čiji je ugrađen titl dovoljan (remember_embedded), i iz ranijih provera.
    embedded = {Path(key).resolve() for key in state.get('embedded') or {}}
    try:
        for video in sorted(embedded):
            if movable(video.parent, embedded) and not t.blocked(video.parent):
                pending.setdefault(str(video.parent), None)
        for folder in translated_folders():
            pending.setdefault(str(folder), None)
    except FAILURES as exc:
        t.report('Downloads: ne mogu da proverim obrađene filmove:', exc)
    for key, last in list(pending.items()):
        folder = Path(key)
        try:
            reason = move_folder(folder) if movable(folder, embedded) else None
        except FAILURES as exc:
            reason = str(exc)
        if reason is None:
            del pending[key]
            continue
        if reason != last:  # isti razlog se ne ponavlja u logu svakih 5 minuta
            t.report(f'Downloads: ne premeštam {folder}: {reason}')
        pending[key] = reason


def signature(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size < t.MIN_VIDEO_BYTES:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def idle(path):
    check = subprocess.run(['/usr/bin/fuser', '-s', str(path)], timeout=20,
                           capture_output=True, env=dict(os.environ, LC_ALL='C'))
    if check.stderr.replace(b'Cannot open a network socket.', b'').strip():
        t.report('Ne mogu pouzdano proveriti otvorene fajlove:', path, check.stderr.decode(errors='replace'))
        return False
    return check.returncode == 1


def candidates(roots):
    for folder in roots:
        for base, files in t.video_folders(folder, onerror=lambda e: t.report('Preskačem:', e)):
            for name in sorted(files):
                path = Path(base) / name
                if path.suffix[1:].lower() not in t.VIDEO or name.lower().startswith('sample.'):
                    continue
                try:
                    sig = signature(path)
                    if sig and not marked(path) and not t.existing_subtitle(path):
                        yield path, sig
                except OSError as exc:
                    t.report('Preskačem:', exc)


def ready(path, sig):
    if t.blocked(path.parent) or marked(path) or t.existing_subtitle(path):
        return False
    if not idle(path):
        t.report(f'Fajl zauzet; provera za ~{RECHECK_MINUTES} min: {path}')
        return False
    if signature(path) != sig:
        t.report(f'Fajl promenjen; provera za ~{RECHECK_MINUTES} min: {path}')
        return False
    return True


def reset_time(value):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if stamp.timestamp() > time.time():
            return stamp.timestamp() + 60
    except (AttributeError, ValueError, OverflowError):
        pass
    return time.time() + 86400


def remember_embedded(path, seen, embedded):
    """Ugrađen titl je dovoljan: premešta film u njegov folder i pamti ga pod novom putanjom."""
    old_key = str(path)
    if ORGANIZE_DOWNLOADS:
        path = move_to_movie_folder(path)
    seen.pop(old_key, None)
    seen[str(path)] = embedded[str(path)] = signature(path)
    return path


AI_CHECKS_PER_SCAN = 5  # da se posle prevoda cele serije pretrage rasporede


def ai_candidates(roots, checked):
    """Video sa AI prevodom kome je prošlo RETRY_INTERVAL od prevoda ili poslednje provere."""
    now = time.time()
    for folder in roots:
        for base, files in t.video_folders(folder, onerror=lambda e: None):
            for name in sorted(files):
                path = Path(base) / name
                if path.suffix[1:].lower() not in t.VIDEO:
                    continue
                try:
                    ai = signature(path) and t.ai_subtitle(path)
                    if not ai:
                        continue
                    made = ai.stat().st_mtime
                except OSError:
                    continue
                last = checked.get(str(path), 0)
                last = max(made, last if isinstance(last, (int, float)) else 0)
                if now - made < t.RETRY_LIFETIME and now - last >= t.RETRY_INTERVAL:
                    yield path


def upgrade_ai(roots, state, api):
    """Povremeno traži pravi titl za video koji ima samo AI prevod. Vraća broj zamenjenih."""
    old = state.get('ai_checked')
    checked = state['ai_checked'] = {
        key: value for key, value in (old.items() if isinstance(old, dict) else ()) if Path(key).exists()}
    replaced = 0
    for path in list(ai_candidates(roots, checked))[:AI_CHECKS_PER_SCAN]:
        if not os.access(path.parent, os.W_OK) or not idle(path):
            continue
        t.report('Tražim pravi titl umesto AI prevoda:', path)
        if api is None:
            api = t.API()
        found = t.replace_ai(api, path)
        checked[str(path)] = time.time()
        replaced += bool(found)
        if api.exhausted is True:
            state['until'] = reset_time(api.reset_utc)
            break
    return replaced


def pause_after(exc, state):
    """Pauza posle greške servera ili mreže."""
    if isinstance(exc, HTTPError):
        t.report(t.http_message(exc))
        if exc.code == 406:
            state['until'] = reset_time(getattr(exc, 'reset_utc', None))
        else:
            state['until'] = time.time() + (3600 if exc.code in (401, 403) else 900)
    else:
        t.report('Provera nije završena:', exc)
        state['until'] = time.time() + 900


FAILURES = (OSError, ValueError, KeyError, EOFError, subprocess.TimeoutExpired)  # HTTPError je OSError


def scan(roots, state):
    if state.get('until', 0) > time.time():
        t.report('Pauza traje do', datetime.fromtimestamp(state['until']))
        return
    previous = state.get('seen', {})
    seen = state['seen'] = {}
    # Video sa ugrađenim titlom ne pretražujemo ponovo dok se fajl ne promeni.
    previous_embedded = state.get('embedded', {}) if isinstance(state.get('embedded'), dict) else {}
    embedded = state['embedded'] = {}
    waiting = searches = saved = blocked = 0
    unwritable = set()
    api = None
    if ORGANIZE_DOWNLOADS:
        tidy_processed_downloads()
    for path, sig in candidates(roots):
        key = str(path)
        seen[key] = sig
        if previous_embedded.get(key) == sig:
            embedded[key] = sig
            continue
        if previous.get(key) != sig:
            waiting += 1
            t.report(f'Nov fajl; pretraga za ~{RECHECK_MINUTES} min ako se ne izmeni: {path}')
            continue
        if path.parent in unwritable or not os.access(path.parent, os.W_OK):
            if path.parent not in unwritable:
                t.report('Nema prava upisa u folder:', path.parent)
                unwritable.add(path.parent)
            blocked += 1
            continue
        try:
            if not ready(path, sig):
                seen.pop(key)
                continue
            new_path = organize_download(path) if ORGANIZE_DOWNLOADS else path
            if new_path != path:
                path = new_path
                sig = signature(path)
                key = str(path)
                seen[key] = sig
            languages, inside = t.search_languages(path)
            if not languages:
                path = remember_embedded(path, seen, embedded)
                t.report(f'Ugrađen titl [{inside}], ne tražim: {path}')
                continue
            t.report('Proveravam:', path)
            if api is None:
                api = t.API()
            if not ready(path, sig):
                continue
            searches += 1
            match = t.choose(api, path, languages)
            if not ready(path, sig):
                continue
            if not match and inside:
                path = remember_embedded(path, seen, embedded)
                t.report(f'Ugrađen titl [{inside}] ostaje, boljeg nema: {path}')
            elif match:
                lang, file_id = match
                if ORGANIZE_DOWNLOADS:
                    path = move_to_movie_folder(path)
                target = path.with_name(f'{path.stem}.{lang}.srt')
                t.download(api, file_id, target)
                if ORGANIZE_DOWNLOADS and downloads_place(path):
                    state.setdefault('to_move', {})[str(path.parent)] = None
                target = t.finish(api, path, target, getattr(api, 'chosen_fps', None))
                saved += 1
                t.report('Sačuvan:', target)
                if api.quota_after_download:
                    t.report('Kvota posle preuzimanja:', api.quota_after_download)
            else:
                mark(path)
                t.report('Nema titla:', path)
            if api.exhausted is True:
                state['until'] = reset_time(api.reset_utc)
                break
        except FAILURES as exc:
            pause_after(exc, state)
            break
    if state.get('until', 0) <= time.time():
        try:
            saved += upgrade_ai(roots, state, api)
        except FAILURES as exc:
            pause_after(exc, state)
    t.rename_folders()
    t.report(f'Čeka potvrdu stabilnosti: {waiting}, bez prava upisa: {blocked}, '
             f'pokrenuto pretraga za video fajlove: {searches}, preuzeto: {saved}')
    if state.get('until', 0) > time.time():
        t.report('Pauza do', datetime.fromtimestamp(state['until']))


def load_state(file):
    try:
        state = json.loads(file.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        state = exc
    if (isinstance(state, dict) and isinstance(state.get('seen', {}), dict)
            and isinstance(state.get('until', 0), (int, float))):
        return state
    broken = file.with_name(file.name + '.bad')
    try:
        os.replace(file, broken)
        t.report('Stanje monitora je neispravno; sačuvano kao', broken, 'i počinjem iz početka.')
    except OSError as exc:
        t.report('Stanje monitora je neispravno i ne mogu da ga sklonim:', exc)
    return {}


def save_state(file, state):
    with tempfile.NamedTemporaryFile('w', dir=STATE, delete=False) as out:
        json.dump(state, out)
    os.replace(out.name, file)


def main():
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (STATE / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        file = STATE / 'state.json'
        state = load_state(file)
        t.report('Počinje provera foldera.')
        scan(ROOTS, state)
        if ORGANIZE_DOWNLOADS:
            save_state(file, state)  # premeštanje na drugi disk može da potraje ili da bude prekinuto
            move_finished(state)
        t.report('Provera završena.')
        save_state(file, state)


if __name__ == '__main__':
    t._source = 'MONITOR'
    main()
