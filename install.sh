#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
    C_RESET=$'\033[0m'
    C_GREEN=$'\033[32m'
    C_CYAN=$'\033[36m'
    C_YELLOW=$'\033[33m'
else
    C_RESET=''
    C_GREEN=''
    C_CYAN=''
    C_YELLOW=''
fi

if (( EUID == 0 )); then
    echo "Pokreni instalaciju kao običan korisnik, bez sudo." >&2
    exit 1
fi
if [[ ! -r /etc/os-release ]]; then
    echo "Ne mogu da prepoznam operativni sistem." >&2
    exit 1
fi
. /etc/os-release
if [[ "${ID:-}" != ubuntu && "${ID:-}" != debian ]]; then
    echo "Nepodržan sistem: ${PRETTY_NAME:-unknown}. Podržani su Ubuntu i Debian." >&2
    exit 1
fi
if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null; then
    echo "Sistem nije pokrenut sa systemd-om. Ovaj sistem nije podržan." >&2
    exit 1
fi

missing=()
command -v python3 >/dev/null || missing+=(python3)
[[ -x /usr/bin/fuser ]] || missing+=(psmisc)
command -v ffprobe >/dev/null || missing+=(ffmpeg)
dpkg-query -W -f='${Status}' dbus-user-session 2>/dev/null | grep -q 'install ok installed' \
    || missing+=(dbus-user-session)
dpkg-query -W -f='${Status}' ca-certificates 2>/dev/null | grep -q 'install ok installed' \
    || missing+=(ca-certificates)
if (( ${#missing[@]} )); then
    echo "Instaliram sistemske zavisnosti: ${missing[*]}. Potrebna je sudo lozinka."
    sudo apt-get update
    sudo apt-get install -y "${missing[@]}"
fi

python3 setup/configure.py

home_dir=$HOME
app_dir="$home_dir/.local/lib/titlovi-cli"
config_dir="$home_dir/.config/titlovi"
state_dir="$home_dir/.local/state/titlovi"
bin_dir="$home_dir/.local/bin"
units_dir="$home_dir/.config/systemd/user"

timer_unit="$units_dir/titlovi-monitor.timer"
service_unit="$units_dir/titlovi-monitor.service"
timer_unit_existed=false
service_unit_existed=false
[[ -e "$timer_unit" ]] && timer_unit_existed=true
[[ -e "$service_unit" ]] && service_unit_existed=true
timer_was_active=false
service_was_active=false
systemctl --user is-active --quiet titlovi-monitor.timer && timer_was_active=true || true
systemctl --user is-active --quiet titlovi-monitor.service && service_was_active=true || true

install -d -m 0700 "$config_dir" "$state_dir"
install -d -m 0755 "$bin_dir" "$units_dir" "$app_dir/setup"
for source in setup/titlovi.py setup/monitor.py setup/translate.py; do
    destination="$app_dir/$source"
    if [[ "$(realpath "$source")" != "$(realpath -m "$destination")" ]]; then
        install -m 0755 "$source" "$destination"
    fi
done
install -m 0644 setup/systemd/titlovi-monitor.timer "$units_dir/"
install -m 0644 setup/systemd/titlovi-monitor.service "$units_dir/"
ln -sfn "$app_dir/setup/titlovi.py" "$bin_dir/titlovi"

# alass (usklađivanje titlova po zvuku): preuzima se samo ako je uključeno i nije već instaliran.
alass_version=2.0.0
alass_url="https://github.com/kaegi/alass/releases/download/v$alass_version/alass-linux64"
alass_sha256="7bd0b9ae7e035d3ba940eacffb21243614df36231d47f21f0b4ce42001ab7fcd"
audio_sync=$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print("da" if c.get("audio_sync", True) is not False else "ne")' "$config_dir/config.json")
if [[ "$audio_sync" == da ]] && ! command -v alass >/dev/null && [[ ! -x "$app_dir/bin/alass" ]]; then
    if [[ "$(uname -m)" != x86_64 ]]; then
        echo "${C_YELLOW}alass postoji samo za x86_64; usklađivanje po zvuku neće raditi.${C_RESET}"
    else
        echo "Preuzimam alass $alass_version sa GitHub-a…"
        install -d -m 0755 "$app_dir/bin"
        tmp_alass=$(mktemp "$app_dir/bin/alass.XXXXXX")
        if python3 - "$alass_url" "$tmp_alass" <<'PY'
import sys, urllib.request
url, target = sys.argv[1:3]
with urllib.request.urlopen(url, timeout=120) as response, open(target, 'wb') as out:
    out.write(response.read(50_000_000))
PY
        then
            actual=$(sha256sum "$tmp_alass" | cut -d' ' -f1)
            if [[ -n "$alass_sha256" && "$actual" != "$alass_sha256" ]]; then
                rm -f "$tmp_alass"
                echo "${C_YELLOW}alass: kontrolni zbir se ne poklapa; ne instaliram ga.${C_RESET}" >&2
            else
                chmod 0755 "$tmp_alass"
                mv "$tmp_alass" "$app_dir/bin/alass"
                echo "alass je instaliran u $app_dir/bin/alass"
            fi
        else
            rm -f "$tmp_alass"
            echo "${C_YELLOW}alass nije preuzet; usklađivanje po zvuku neće raditi dok ponovo ne pokreneš instaler.${C_RESET}" >&2
        fi
    fi
fi

if [[ ":$PATH:" != *":$bin_dir:"* ]]; then
    echo "Dodaj $bin_dir u PATH ako komanda titlovi nije pronađena."
fi

systemctl --user daemon-reload
systemctl --user enable --now titlovi-monitor.timer
if [[ "$service_was_active" == true ]]; then
    service_start_result="servis je već bio pokrenut"
else
    systemctl --user start --no-block titlovi-monitor.service
    service_start_result="pokretanje servisnog ciklusa je zatraženo"
fi

interval=$(awk -F= '/^OnUnitInactiveSec=/{print $2; exit}' "$timer_unit")
[[ -n "$interval" ]] || interval="nije podešeno"
timer_status=$(systemctl --user is-active titlovi-monitor.timer 2>/dev/null || true)
timer_enabled=$(systemctl --user is-enabled titlovi-monitor.timer 2>/dev/null || true)

echo
echo "${C_GREEN}Instalacija je završena.${C_RESET}"
if [[ "$service_unit_existed" == true ]]; then
    echo "${C_CYAN}Monitor servis: jedinica je postojala i ažurirana je.${C_RESET}"
else
    echo "${C_CYAN}Monitor servis: jedinica je napravljena.${C_RESET}"
fi
if [[ "$timer_unit_existed" == true ]]; then
    echo "${C_CYAN}Tajmer: jedinica je postojala i ažurirana je.${C_RESET}"
else
    echo "${C_CYAN}Tajmer: jedinica je napravljena.${C_RESET}"
fi
echo "${C_CYAN}Tajmer: $timer_status, automatsko pokretanje: $timer_enabled.${C_RESET}"
echo "${C_YELLOW}Učestalost provere: nakon početnih 30 sekundi, pa svakih $interval od završetka ciklusa.${C_RESET}"
echo "${C_GREEN}Servis: $service_start_result.${C_RESET}"
echo "Komanda: $bin_dir/titlovi"
echo "Praćenje loga: tail -f ~/.titlovi-cli.log"

