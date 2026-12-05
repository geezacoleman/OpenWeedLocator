#!/usr/bin/env bash
# What this unit exposes and how it is set, in one run (v3.30).
#
#   bash ~/owl/tools/ce_audit.sh            (sudo shows more: firewall rules)
#
# Reads only. Changes nothing, starts nothing, prints no password, token or
# key. For the bench record of a release: run it on the reference unit and
# keep the output. Every check says "not available" where the tool or file is
# missing, so it runs on an OWL, on the in-cab controller and on a desk PC.

set -u
REPO_DIR="${OWL_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

section() { printf '\n== %s ==\n' "$1"; }
have() { command -v "$1" >/dev/null 2>&1; }
# run LABEL COMMAND...: the output, or why there is none
run() {
    local label="$1"; shift
    if ! have "$1"; then
        echo "$label: not available ($1 not installed)"
        return 0
    fi
    local out
    out="$("$@" 2>&1)" || true
    if [[ -n "$out" ]]; then
        echo "$label:"
        printf '%s\n' "$out" | sed 's/^/  /'
    else
        echo "$label: none"
    fi
}
# state FILE-OR-NOTE: present or absent, never the content
present() { if [[ -e "$2" ]]; then echo "$1: present"; else echo "$1: absent"; fi; }
service() {
    if have systemctl; then
        echo "$1: $(systemctl is-enabled "$1" 2>/dev/null || echo not-installed), $(systemctl is-active "$1" 2>/dev/null || true)"
    else
        echo "$1: not available (no systemctl)"
    fi
}

section "Unit"
date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || true
echo "hostname: $(hostname 2>/dev/null || echo unknown)"
[[ -r /etc/os-release ]] && grep '^PRETTY_NAME=' /etc/os-release
echo "kernel: $(uname -r 2>/dev/null || echo unknown)"
if have git && [[ -d "$REPO_DIR/.git" ]]; then
    echo "software: $(git -C "$REPO_DIR" describe --tags --always 2>/dev/null) ($(git -C "$REPO_DIR" rev-parse --short HEAD 2>/dev/null))"
fi
if [[ -f "$REPO_DIR/version.py" ]]; then
    awk '/^ +(major|minor|patch): int = / { v = v (v == "" ? "" : ".") $4 }
         /^APP_CONTRACT_VERSION = / { c = $3 }
         END { print "version.py: " v ", app contract " c }' "$REPO_DIR/version.py"
fi
present "sold-by-Noktura marker (/etc/owl-release/factory)" /etc/owl-release/factory
present "release key (/etc/owl-release/allowed_signers)" /etc/owl-release/allowed_signers

section "Listening sockets"
if have ss; then
    run "TCP and UDP listeners" ss -H -tuln
else
    run "TCP and UDP listeners" netstat -tuln
fi

section "Firewall"
if have ufw; then
    if [[ $EUID -eq 0 ]]; then
        run "ufw" ufw status verbose
    else
        echo "ufw: run with sudo to list the rules"
    fi
else
    echo "ufw: not available (ufw not installed)"
fi
service owl-no-forward.service
[[ -r /proc/sys/net/ipv4/ip_forward ]] && echo "ip_forward: $(cat /proc/sys/net/ipv4/ip_forward)"

section "Radios"
run "rfkill" rfkill list
if have bluetoothctl; then echo "bluetoothctl: installed"; else echo "bluetoothctl: not installed"; fi
service bluetooth.service
if [[ -r /boot/firmware/config.txt ]]; then
    grep -nE '^dtoverlay=disable-bt|^dtoverlay=disable-wifi|^dtparam=pciex1' /boot/firmware/config.txt \
        || echo "config.txt: no disable-bt, disable-wifi or pciex1 line"
fi
run "regulatory domain" iw reg get
if have nmcli; then
    echo "Wi-Fi profiles (name, band):"
    nmcli -t -f NAME,TYPE connection show 2>/dev/null | awk -F: '$2 ~ /wireless/ { print $1 }' | while IFS= read -r name; do
        echo "  $name: band $(nmcli -g 802-11-wireless.band connection show "$name" 2>/dev/null || echo '?')"
    done
else
    echo "Wi-Fi profiles: not available (nmcli not installed)"
fi

section "Remote access"
service ssh.service
service ssh.socket
present "SSH lockout (/etc/ssh/sshd_config.d/60-owl-lockout.conf)" /etc/ssh/sshd_config.d/60-owl-lockout.conf
[[ -r /etc/ssh/sshd_config.d/60-owl-lockout.conf ]] && sed 's/^/  /' /etc/ssh/sshd_config.d/60-owl-lockout.conf

section "Services"
for unit in owl.service owl-dash.service owl-firstboot.service owl-controller.service mosquitto.service \
            nginx.service avahi-daemon.service owl-erase.service owl-os-updates.service \
            owl-os-updates-download.timer; do
    service "$unit"
done

section "Helpers and sudo rules (names only)"
ls /usr/local/sbin 2>/dev/null | grep '^owl-' | sed 's/^/  /' || echo "  none"
ls /etc/sudoers.d 2>/dev/null | grep -i owl | sed 's/^/  /' || echo "  none"

section "Message broker"
for conf in /etc/mosquitto/conf.d/*.conf; do
    [[ -r "$conf" ]] || continue
    echo "$conf:"
    grep -E '^(listener|allow_anonymous|password_file|bind_address|connection|address) ' "$conf" | sed 's/^/  /'
done
present "rig logins (/etc/mosquitto/owl_passwd)" /etc/mosquitto/owl_passwd

section "Operating system updates"
present "security source (/etc/owl-release/debian-security.list)" /etc/owl-release/debian-security.list
if [[ -r /var/lib/owl/os-updates.json ]]; then
    sed 's/^/  /' /var/lib/owl/os-updates.json
else
    echo "state: none recorded"
fi

section "Logs"
if [[ -d "$REPO_DIR/logs/security" ]]; then
    echo "security log entries: $(cat "$REPO_DIR"/logs/security/security*.jsonl 2>/dev/null | wc -l | tr -d ' ')"
else
    echo "security log: none yet"
fi
present "journal on disk (/etc/systemd/journald.conf.d/60-owl.conf)" /etc/systemd/journald.conf.d/60-owl.conf

echo
echo "Done. Nothing was changed."
