import sys
import termios
import tty
import json
import os
from pathlib import Path

def masked_input(prompt):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("Unos API ključa i lozinke zahteva interaktivni terminal.")
    fd = sys.stdin.fileno()
    previous = termios.tcgetattr(fd)
    value = []
    try:
        tty.setcbreak(fd)
        settings = termios.tcgetattr(fd)
        settings[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSADRAIN, settings)
        sys.stdout.write(prompt)
        sys.stdout.flush()
        while True:
            char = sys.stdin.read(1)
            if char in ("\n", "\r"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return "".join(value)
            if char in ("\x03", "\x04"):
                raise KeyboardInterrupt
            if char in ("\x7f", "\b"):
                if value:
                    value.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if char.isprintable():
                value.append(char)
                sys.stdout.write("*")
                sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, previous)


config_dir = Path.home() / ".config/titlovi"
config_file = config_dir / "config.json"
config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
try:
    config = json.loads(config_file.read_text(encoding="utf-8"))
except (FileNotFoundError, json.JSONDecodeError):
    config = {}

print("\nOpenSubtitles nalog")
username = input("Korisničko ime" + (f" [{config.get('username','')}]" if config.get("username") else "") + ": ").strip()
if not username:
    username = config.get("username", "")
api_key = masked_input("API ključ" + (" [sačuvani]" if config.get("api_key") else "") + ": ").strip()
if not api_key:
    api_key = config.get("api_key", "")
password = masked_input("Lozinka" + (" [sačuvana]" if config.get("password") else "") + ": ")
if not password:
    password = config.get("password", "")
if not username or not api_key or not password:
    raise SystemExit("Korisničko ime, API ključ i lozinka su obavezni.")

print("\nFolderi za monitoring")
old = config.get("monitor_folders", [])
if old:
    print("Trenutni folderi:")
    for item in old:
        print(" -", item)
print("Unesi kompletnu novu listu foldera. Prazan prvi unos zadržava postojeću listu.")
print("Unesi - kao prvi unos da obrišeš postojeću listu. Prazan unos završava listu.")
folders = []
first = True
while True:
    value = input("Folder: ").strip()
    if first and not value and old:
        folders = list(old)
        break
    if first and value == "-":
        break
    first = False
    if not value:
        break
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        print("Folder ne postoji ili nije dostupan. Pokušaj ponovo.")
        continue
    if str(path) not in folders:
        folders.append(str(path))
if not folders:
    folders = [str(Path.home() / "Downloads")]
    print("Koristiću", folders[0])

print("\nUređivanje foldera u ~/Downloads")
print("Monitor može da preimenuje folder sa filmom u Naziv Filma (godina) i iz njega obriše slike")
print("i .txt fajlove, a video koji je direktno u ~/Downloads da premesti u novi folder tog imena")
print("kada pronađe titl. Kad je titl preuzet, preveden ili ugrađen, folder filma premešta u ~/Filmovi.")
print("Ostali folderi se ne diraju.")
organize = config.get("organize_downloads", True) is not False
while True:
    answer = input("Uključiti ovu mogućnost? " + ("[D/n]" if organize else "[d/N]") + ": ").strip().casefold()
    if not answer:
        break
    if answer in ("d", "da", "y", "yes"):
        organize = True
        break
    if answer in ("n", "ne", "no"):
        organize = False
        break
    print("Odgovori sa D (da) ili N (ne).")
print("Uređivanje foldera je", "uključeno." if organize else "isključeno.")

print("\nUsklađivanje titlova po zvuku")
print("Posle preuzimanja program alass poredi titl sa govorom u filmu i pomera replike koje kasne")
print("ili žure. Traje od nekoliko desetina sekundi do minuta po filmu. Instaler preuzima alass sa GitHub-a.")
audio_sync = config.get("audio_sync", True) is not False
while True:
    answer = input("Uključiti usklađivanje po zvuku? " + ("[D/n]" if audio_sync else "[d/N]") + ": ").strip().casefold()
    if not answer:
        break
    if answer in ("d", "da", "y", "yes"):
        audio_sync = True
        break
    if answer in ("n", "ne", "no"):
        audio_sync = False
        break
    print("Odgovori sa D (da) ili N (ne).")
print("Usklađivanje po zvuku je", "uključeno." if audio_sync else "isključeno.")

config.update(username=username, api_key=api_key, password=password, monitor_folders=folders,
              organize_downloads=organize, audio_sync=audio_sync)
config.pop("notifications", None)
tmp = config_file.with_suffix(".tmp")
tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
tmp.replace(config_file)
os.chmod(config_dir, 0o700)
print("Podešavanja su sačuvana privatno u", config_file)
