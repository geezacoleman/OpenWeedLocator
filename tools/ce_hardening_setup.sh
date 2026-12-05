#!/usr/bin/env bash
# Root-side security settings for the OWL (v3.30).
#
#   sudo bash ~/owl/tools/ce_hardening_setup.sh [--factory]
#
# owl_setup.sh, controller/shared/setup.sh and the in-cab controller setup run
# this. A unit that reached 3.30 by a software update (which runs as the OWL
# user, never root) needs it run once by hand. Safe to re-run: every step
# checks before it changes anything.
#
# Every unit:
#   /opt/owl-dash-config.txt        no hotspot password, correct broker line
#   /usr/local/sbin/owl-no-forward  + owl-no-forward.service: the OWL is never
#                                   a router, so a phone on its hotspot reaches
#                                   the OWL and nothing behind it
#   firewall port 8500              closed on an OWL (nothing listens there);
#                                   on the in-cab controller open only while
#                                   CONTROLLER.ini has [GPS] source = tcp
#
# Every OWL (not the in-cab controller):
#   /usr/local/sbin/owl-ssh-switch  SSH off and on from the app
#   /usr/local/sbin/owl-erase       + owl-erase.service: erase everything,
#                                   asked for in the app, done at the next start
#   /etc/owl-release/allowed_signers
#                                   the key releases are signed with
#   /etc/systemd/journald.conf.d/60-owl.conf
#                                   system journal kept on disk, 50 MB at most
#
# The in-cab controller (--controller):
#   /usr/local/sbin/owl-broker-login
#                                   logins of the rig's broker; asked for only
#                                   when CONTROLLER.ini has
#                                   [MQTT] require_login = True
#
# Factory units only (--factory, remembered in /etc/owl-release/factory):
#   /etc/ssh/sshd_config.d/60-owl-lockout.conf
#                                   repeated failed SSH logins lock that
#                                   address out for 5 minutes
#   /boot/firmware/config.txt       Bluetooth off (takes effect after a reboot)
#   /usr/local/sbin/owl-os-updates  + timer: Debian security updates, fetched
#                                   when online, installed beside the OWL at
#                                   start-up (never holds the OWL back)
#   unsigned or older releases      refused by the updater
#
# A self-built OWL is left alone on those: run with --factory to opt in.
#
# Exit: 0 done, 1 something failed (the lines above say what).

set -u

R="${OWL_SYSTEM_ROOT:-}"                     # tests point this at a scratch directory
OWL_USER="${OWL_USER:-${SUDO_USER:-$(whoami)}}"
REPO_DIR="${OWL_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

POLICY_DIR="$R/etc/owl-release"
FACTORY_MARKER="$POLICY_DIR/factory"
SUMMARY_FILE="$R/opt/owl-dash-config.txt"
NO_FORWARD_BIN="$R/usr/local/sbin/owl-no-forward"
NO_FORWARD_UNIT="$R/etc/systemd/system/owl-no-forward.service"
CONTROLLER_UNIT="$R/etc/systemd/system/owl-controller.service"
CONTROLLER_INI="$REPO_DIR/config/CONTROLLER.ini"
SSHD_CONFIG="$R/etc/ssh/sshd_config"
SSHD_DROPIN="$R/etc/ssh/sshd_config.d/60-owl-lockout.conf"
BOOT_CONFIG="$R/boot/firmware/config.txt"
BT_MARKER="# OWL: Bluetooth off (tools/ce_hardening_setup.sh)"
GPS_TCP_PORT_DEFAULT=8500

FACTORY=0
ROLE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --factory) FACTORY=1; shift ;;
        --controller) ROLE="controller"; shift ;;
        -h|--help) sed -n '2,48p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] unknown option: $1" >&2; exit 1 ;;
    esac
done

if [[ $EUID -ne 0 && -z "$R" ]]; then
    echo "[ERROR] run with sudo: sudo bash $0" >&2
    exit 1
fi
if [[ -z "$OWL_USER" || "$OWL_USER" == "root" ]]; then
    echo "[ERROR] run it with sudo from the OWL user's account, not as root" >&2
    exit 1
fi

failed=0
reboot_needed=0

# A command that changes the system. Under OWL_SYSTEM_ROOT (tests) it is only
# written down, so a test never touches the machine it runs on.
sys() {
    if [[ -n "$R" ]]; then
        printf '%s\n' "$*" >> "$R/commands.log"
        return 0
    fi
    "$@"
}

# ini_get FILE SECTION KEY: the value, or nothing
ini_get() {
    [[ -f "$1" ]] || return 0
    awk -v sec="$2" -v key="$3" '
        { sub(/\r$/, "") }
        /^[[:space:]]*\[.*\][[:space:]]*$/ {
            cur = $0; gsub(/^[[:space:]]*\[|\][[:space:]]*$/, "", cur); next
        }
        cur == sec && index($0, "=") {
            k = substr($0, 1, index($0, "=") - 1); gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
            if (k == key) {
                v = substr($0, index($0, "=") + 1); gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
                print v; exit
            }
        }' "$1"
}

if [[ -z "$ROLE" ]]; then
    if [[ -f "$CONTROLLER_UNIT" ]]; then ROLE="controller"; else ROLE="owl"; fi
fi

# ---- Which kind of unit ---------------------------------------------------------
# Factory units get the full set. The choice is written down once, root-owned,
# so the software and a later re-run without the flag both know.
unit_kind() {
    if ! install -d -m 755 "$POLICY_DIR"; then
        echo "[ERROR] could not create ${POLICY_DIR#$R}" >&2
        failed=1
        return
    fi
    if [[ "$FACTORY" == "1" && ! -f "$FACTORY_MARKER" ]]; then
        if printf 'factory\n' > "$FACTORY_MARKER" && chmod 644 "$FACTORY_MARKER"; then
            :
        else
            echo "[ERROR] could not write ${FACTORY_MARKER#$R}" >&2
            failed=1
        fi
    fi
    if [[ -f "$FACTORY_MARKER" ]]; then
        FACTORY=1
        echo "[OK] factory unit (${FACTORY_MARKER#$R})"
    else
        echo "[OK] self-built unit: SSH lockout and Bluetooth are left as they are (--factory turns them on)"
    fi
}

# ---- Install summary file: no secrets, no stale broker address -----------------
clean_summary_file() {
    [[ -f "$SUMMARY_FILE" ]] || return 0
    if grep -qiE 'password|Network Access: 10\.42\.0\.1:1883' "$SUMMARY_FILE"; then
        if sed -i -e '/[Pp]assword/d' \
                  -e 's/^- Network Access: 10\.42\.0\.1:1883.*/- Network Access: none (this OWL only)/' \
                  "$SUMMARY_FILE"; then
            echo "[OK] hotspot password removed from ${SUMMARY_FILE#$R}"
        else
            echo "[ERROR] could not clean ${SUMMARY_FILE#$R}" >&2
            failed=1
        fi
    else
        echo "[OK] ${SUMMARY_FILE#$R} holds no password"
    fi
}

# ---- The hotspot does not route -----------------------------------------------
# NetworkManager's shared mode hands out addresses (wanted) and also forwards
# and NATs to any other interface (not wanted). Its rules live in the filter
# and nat tables; a DROP in mangle FORWARD is seen first and is not theirs to
# remove. Nothing on an OWL needs forwarding, so all of it is dropped.
block_forwarding() {
    [[ "$ROLE" == "owl" ]] || return 0
    if ! install -d -m 755 "$(dirname "$NO_FORWARD_BIN")" "$(dirname "$NO_FORWARD_UNIT")"; then
        echo "[ERROR] could not create the directories for owl-no-forward" >&2
        failed=1
        return
    fi
    cat > "$NO_FORWARD_BIN" <<'EOF'
#!/bin/sh
# Managed by OWL tools/ce_hardening_setup.sh
# The OWL is never a router: nothing passes from its hotspot to another
# network or back. Run at every start by owl-no-forward.service.
rc=0
if command -v iptables >/dev/null 2>&1; then
    iptables -w 5 -t mangle -C FORWARD -j DROP 2>/dev/null \
        || iptables -w 5 -t mangle -I FORWARD 1 -j DROP || rc=1
else
    rc=1
fi
if command -v ip6tables >/dev/null 2>&1; then
    ip6tables -w 5 -t mangle -C FORWARD -j DROP 2>/dev/null \
        || ip6tables -w 5 -t mangle -I FORWARD 1 -j DROP 2>/dev/null || true
fi
exit $rc
EOF
    cat > "$NO_FORWARD_UNIT" <<'EOF'
# Managed by OWL tools/ce_hardening_setup.sh
[Unit]
Description=OWL: no packet forwarding (the hotspot does not route)
DefaultDependencies=no
Before=network-pre.target
Wants=network-pre.target local-fs.target
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/owl-no-forward

[Install]
WantedBy=multi-user.target
EOF
    chmod 755 "$NO_FORWARD_BIN" && chmod 644 "$NO_FORWARD_UNIT"
    if [[ -z "$R" ]]; then
        chown root:root "$NO_FORWARD_BIN" "$NO_FORWARD_UNIT"
        if ! command -v iptables >/dev/null 2>&1; then
            echo "[WARN] iptables not found: forwarding is not blocked (it only matters with the OWL hotspot)" >&2
            return
        fi
    fi
    sys systemctl daemon-reload
    sys systemctl enable owl-no-forward.service
    # restart, not start: a setup re-run may have reset the firewall since
    if sys systemctl restart owl-no-forward.service; then
        echo "[OK] the hotspot does not route to other networks (owl-no-forward.service)"
    else
        echo "[ERROR] owl-no-forward.service did not start: forwarding is not blocked" >&2
        failed=1
    fi
}

# ---- Port 8500 (GNSS over TCP) only where something listens --------------------
gps_tcp_port() {
    # An OWL never listens on 8500: only the in-cab controller takes NMEA over
    # TCP, and only with [GPS] source = tcp ('enable = True' is the old spelling).
    if [[ -z "$R" ]] && ! command -v ufw >/dev/null 2>&1; then
        echo "[OK] no ufw firewall on this unit: port 8500 not managed"
        return
    fi
    local port="$GPS_TCP_PORT_DEFAULT" source="" legacy=""
    if [[ "$ROLE" == "controller" ]]; then
        source="$(ini_get "$CONTROLLER_INI" GPS source | tr 'A-Z' 'a-z')"
        legacy="$(ini_get "$CONTROLLER_INI" GPS enable | tr 'A-Z' 'a-z')"
        port="$(ini_get "$CONTROLLER_INI" GPS nmea_port)"
        [[ "$port" =~ ^[0-9]+$ ]] || port="$GPS_TCP_PORT_DEFAULT"
        if [[ "$source" == "tcp" || ( -z "$source" || "$source" == "none" ) && "$legacy" == "true" ]]; then
            if sys ufw allow "${port}/tcp" comment 'GPS NMEA over TCP' >/dev/null; then
                echo "[OK] port ${port} open: this controller takes GPS over TCP"
            else
                echo "[ERROR] could not open port ${port} for GPS over TCP" >&2
                failed=1
            fi
            return
        fi
    fi
    sys ufw delete allow "${port}/tcp" >/dev/null 2>&1 || true
    [[ "$port" == "$GPS_TCP_PORT_DEFAULT" ]] || sys ufw delete allow "${GPS_TCP_PORT_DEFAULT}/tcp" >/dev/null 2>&1 || true
    if [[ "$ROLE" == "controller" ]]; then
        echo "[OK] port ${port} closed: GPS over TCP is not in use (set [GPS] source = tcp and run this again to open it)"
    else
        echo "[OK] port ${GPS_TCP_PORT_DEFAULT} closed: nothing on an OWL listens there"
    fi
}

# ---- SSH: repeated failed logins lock that address out (factory) ---------------
# OpenSSH's own per-source penalties (9.8 and later; Trixie has 10.0). No extra
# package, the login stack is not touched, and only the address that failed is
# refused, so nobody on the network can lock the owner out. Two failed login
# sessions in a row (six wrong passwords with the standard client) and that
# address is refused for 5 minutes, then it works again by itself.
ssh_lockout() {
    [[ "$FACTORY" == "1" && "$ROLE" == "owl" ]] || return 0
    if [[ ! -f "$SSHD_CONFIG" ]]; then
        echo "[WARN] ${SSHD_CONFIG#$R} not found: SSH lockout not set" >&2
        return
    fi
    if ! grep -qiE '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/' "$SSHD_CONFIG"; then
        echo "[ERROR] ${SSHD_CONFIG#$R} does not read sshd_config.d: SSH lockout not set" >&2
        failed=1
        return
    fi
    install -d -m 755 "$(dirname "$SSHD_DROPIN")"
    local tmp
    tmp="$(mktemp)"
    cat > "$tmp" <<'EOF'
# Managed by OWL tools/ce_hardening_setup.sh
# Two failed login sessions in a row from one address: that address is refused
# for 5 minutes. Other addresses are not affected.
PerSourcePenalties authfail:151s min:300s max:301s
EOF
    if [[ -f "$SSHD_DROPIN" ]] && cmp -s "$tmp" "$SSHD_DROPIN"; then
        rm -f "$tmp"
        echo "[OK] SSH lockout already set"
        return
    fi
    local previous=""
    if [[ -f "$SSHD_DROPIN" ]]; then
        previous="$(mktemp)"
        cp "$SSHD_DROPIN" "$previous"
    fi
    install -m 644 "$tmp" "$SSHD_DROPIN"
    rm -f "$tmp"
    # Never leave sshd with a config it cannot read: check, and put back what
    # was there if this OpenSSH does not know the option.
    if [[ -z "$R" ]] && ! sshd -t >/dev/null 2>&1; then
        if [[ -n "$previous" ]]; then mv "$previous" "$SSHD_DROPIN"; else rm -f "$SSHD_DROPIN"; fi
        echo "[ERROR] this OpenSSH rejected the lockout setting (it needs 9.8 or later); SSH is unchanged" >&2
        failed=1
        return
    fi
    [[ -z "$previous" ]] || rm -f "$previous"
    sys systemctl reload ssh.service || sys systemctl try-restart ssh.service || true
    echo "[OK] SSH lockout: two failed login sessions lock that address out for 5 minutes"
}

# ---- Bluetooth off (factory) ---------------------------------------------------
bluetooth_off() {
    [[ "$FACTORY" == "1" && "$ROLE" == "owl" ]] || return 0
    sys systemctl disable --now bluetooth.service hciuart.service >/dev/null 2>&1 || true
    if [[ ! -f "$BOOT_CONFIG" ]]; then
        echo "[WARN] ${BOOT_CONFIG#$R} not found: Bluetooth not switched off in the boot configuration" >&2
        return
    fi
    if grep -qE '^dtoverlay=disable-bt([[:space:]]|$)' "$BOOT_CONFIG"; then
        echo "[OK] Bluetooth already off in the boot configuration"
        return
    fi
    # Its own [all] header, so an earlier [cm5] or [pi4] filter in the file
    # cannot swallow the line.
    if printf '\n%s\n[all]\ndtoverlay=disable-bt\n' "$BT_MARKER" >> "$BOOT_CONFIG"; then
        reboot_needed=1
        echo "[OK] Bluetooth off in the boot configuration"
    else
        echo "[ERROR] could not write ${BOOT_CONFIG#$R}" >&2
        failed=1
    fi
}

# ---- Root-owned helpers the dashboard may run -----------------------------------
# sudo must never point at a file the OWL user can edit (the repo is theirs),
# so each helper is written here, root-owned, and the sudo rule names it with
# the only words it accepts. install_helper NAME RULE-ARGS < script text
install_helper() {
    local name="$1" rule_args="$2" installed="/usr/local/sbin/$1"
    local helper="$R$installed" rule_file="$R/etc/sudoers.d/96-$1"
    local rule="" word tmp
    if ! install -d -m 755 "$R/usr/local/sbin" "$R/etc/sudoers.d" || ! cat > "$helper" || ! chmod 755 "$helper"; then
        echo "[ERROR] could not write $installed" >&2
        failed=1
        return 1
    fi
    sys chown root:root "$helper"
    if [[ -z "$rule_args" ]]; then
        rule="$installed \"\""
    else
        for word in $rule_args; do
            rule="${rule:+$rule, }$installed $word"
        done
    fi
    tmp=$(mktemp) || { failed=1; return 1; }
    printf '# Managed by tools/ce_hardening_setup.sh\n%s ALL=(root) NOPASSWD: %s\n' "$OWL_USER" "$rule" > "$tmp"
    # A sudoers file with a mistake in it locks sudo for everyone: check first
    if [[ -z "$R" ]] && ! visudo -cf "$tmp" >/dev/null 2>&1; then
        rm -f "$tmp"
        echo "[ERROR] the sudo rule for $installed did not pass visudo; not installed" >&2
        failed=1
        return 1
    fi
    if ! install -m 440 "$tmp" "$rule_file"; then
        rm -f "$tmp"
        echo "[ERROR] could not write /etc/sudoers.d/96-$name" >&2
        failed=1
        return 1
    fi
    rm -f "$tmp"
    sys chown root:root "$rule_file"
    return 0
}

# ---- SSH switch: the owner can turn SSH off, and on again, from the app --------
ssh_switch_helper() {
    [[ "$ROLE" == "owl" ]] || return 0
    install_helper owl-ssh-switch "on off" <<'EOF' || return
#!/bin/sh
# Managed by OWL tools/ce_hardening_setup.sh. Turns the SSH service on or off.
# Takes one word, on or off, and nothing else. A session that is already open
# stays open; "off" stops new ones, now and after a restart.
set -u
case "${1:-}" in
    on)
        systemctl unmask ssh.service ssh.socket >/dev/null 2>&1
        systemctl enable --now ssh.service
        ;;
    off)
        systemctl disable --now ssh.socket >/dev/null 2>&1
        systemctl disable --now ssh.service
        ;;
    *)
        echo "usage: owl-ssh-switch on|off" >&2
        exit 2
        ;;
esac
EOF
    echo "[OK] SSH switch installed (/usr/local/sbin/owl-ssh-switch)"
}

# ---- Erase everything: asked for in the app, done at the next start ------------
# "request" (the dashboard, through sudo) checks there is a way back in, leaves
# a marker and restarts the unit. "run" (owl-erase.service, before the OWL and
# its dashboard start) does the erase and removes the marker last, so an erase
# cut off by a power loss is run again from the top at the next start.
erase_helper() {
    [[ "$ROLE" == "owl" ]] || return 0
    local unit="$R/etc/systemd/system/owl-erase.service"
    local helper_text
    helper_text=$(cat <<'EOF'
#!/bin/bash
# Managed by OWL tools/ce_hardening_setup.sh. Erase everything (3.30).
#   owl-erase request   check, leave the marker, restart the unit
#   owl-erase run       at start-up (owl-erase.service): erase, then let the OWL start
set -u
OWL_USER="@OWL_USER@"
REPO="@REPO@"
STATE_DIR=/var/lib/owl
MARKER="$STATE_DIR/erase-pending"
SETUP_PSK_FILE=/etc/owl-identity/setup_psk
SSH_FACTORY_HASH=/etc/owl-identity/ssh_factory_hash
FIRSTBOOT_FLAG=/boot/firmware/owl-firstboot.flag
MAX_ATTEMPTS=3

# Every saved Wi-Fi profile that is the OWL's own hotspot
hotspots() {
    nmcli -t -f UUID,TYPE connection show 2>/dev/null | while IFS=: read -r uuid type; do
        [ "$type" = "802-11-wireless" ] || continue
        if [ "$(nmcli -g 802-11-wireless.mode connection show "$uuid" 2>/dev/null)" = "ap" ]; then
            echo "$uuid"
        fi
    done
}

security_log() {
    runuser -u "$OWL_USER" -- /usr/bin/python3 -I "$REPO/utils/security_log.py" "$@" interface=system >/dev/null 2>&1
}

case "${1:-}" in
request)
    # A part-way update holds copies of the old settings to roll back to,
    # and a roll-back after the erase would bring them back
    if [ -e "$REPO/.update_journal.json" ]; then
        echo "update_in_progress" >&2
        exit 4
    fi
    # After the erase the ways in are the setup hotspot and a cable. A unit
    # with neither would be erased and then unreachable: refuse.
    if [ -z "$(hotspots)" ] && ! nmcli -t -f TYPE,STATE device 2>/dev/null | grep -q '^ethernet:connected'; then
        echo "no_way_back" >&2
        exit 3
    fi
    if ! mkdir -p "$STATE_DIR" || ! printf '0\n' > "$MARKER"; then
        echo "could not leave the erase marker" >&2
        exit 1
    fi
    sync
    # In 3 seconds, so the app gets its answer first
    systemd-run --quiet --collect --on-active=3 /usr/bin/systemctl reboot || /usr/bin/systemctl reboot
    ;;
run)
    [ "$(id -u)" = "0" ] || { echo "owl-erase run: root only" >&2; exit 1; }
    [ -f "$MARKER" ] || exit 0
    attempts=$(head -n 1 "$MARKER" 2>/dev/null | tr -cd '0-9' | cut -c 1-3)
    attempts=$(( ${attempts:-0} + 1 ))
    if [ "$attempts" -gt "$MAX_ATTEMPTS" ]; then
        # Something will not go. Stop trying, or every start would erase
        # whatever the owner has recorded since.
        rm -f "$MARKER"; sync
        security_log erase failed reason=gave_up
        echo "owl-erase: gave up after $MAX_ATTEMPTS tries" >&2
        exit 1
    fi
    printf '%s\n' "$attempts" > "$MARKER"; sync
    problems=0

    # 1. The owner's files: recordings, profiles, models, logs, device token,
    #    Noktura link details. Run as the OWL user; it is their home.
    if ! runuser -u "$OWL_USER" -- /usr/bin/python3 -I "$REPO/tools/erase_user_data.py"; then
        echo "owl-erase: some files would not go" >&2
        problems=1
    fi

    # 2. Saved Wi-Fi networks, except the OWL's own hotspot
    keep=" $(hotspots | tr '\n' ' ')"
    for uuid in $(nmcli -t -f UUID,TYPE connection show 2>/dev/null | grep ':802-11-wireless$' | cut -d: -f1); do
        case "$keep" in *" $uuid "*) continue ;; esac
        nmcli connection delete uuid "$uuid" >/dev/null 2>&1 || problems=1
    done

    # 3. The hotspot: back on at start, on this unit's own setup password. A
    #    unit with no stored setup password keeps the one it has, because a
    #    new one would be a password nobody has been shown.
    for uuid in $(hotspots); do
        nmcli connection modify uuid "$uuid" connection.autoconnect yes >/dev/null 2>&1 || problems=1
        if [ -s "$SETUP_PSK_FILE" ]; then
            nmcli connection modify uuid "$uuid" wifi-sec.key-mgmt wpa-psk \
                wifi-sec.psk "$(head -n 1 "$SETUP_PSK_FILE" | tr -d '\r\n')" >/dev/null 2>&1 || problems=1
        fi
    done

    # 4. The Noktura link: the bridge and its sudo rule (the stored credential
    #    went with the owner's files). The unit is not released in Noktura.
    rm -f /etc/mosquitto/conf.d/owl-cloud.conf /etc/sudoers.d/98-owl-cloud || problems=1

    # 5. SSH as shipped: on, with the password the unit left the factory
    #    with (a unit that has one stored), and no keys left behind. Keys stay
    #    where SSH takes no passwords: they are then the only way in.
    if [ -x /usr/local/sbin/owl-ssh-switch ]; then
        /usr/local/sbin/owl-ssh-switch on >/dev/null 2>&1 || true
    fi
    if [ -s "$SSH_FACTORY_HASH" ]; then
        hash=$(head -n 1 "$SSH_FACTORY_HASH" | tr -d '\r\n')
        if printf '%s' "$hash" | grep -Eq '^[$][0-9a-z]+[$][./A-Za-z0-9$=,]{20,250}$'; then
            usermod -p "$hash" "$OWL_USER" >/dev/null 2>&1 || problems=1
        fi
    fi
    if [ "$(sshd -T 2>/dev/null | awk '$1 == "passwordauthentication" { print $2 }')" = "yes" ]; then
        owl_home=$(getent passwd "$OWL_USER" | cut -d: -f6)
        if [ -n "$owl_home" ]; then
            rm -f "$owl_home/.ssh/authorized_keys" "$owl_home/.ssh/authorized_keys2" || problems=1
        fi
    fi

    # 6. The system journal (logins and addresses)
    journalctl --rotate >/dev/null 2>&1 || true
    journalctl --vacuum-time=1s >/dev/null 2>&1 || true

    # 7. Start in setup again
    rm -f "$STATE_DIR/firstboot_state.json"
    if [ -f /etc/systemd/system/owl-firstboot.service ]; then
        : > "$FIRSTBOOT_FLAG" || problems=1
    fi

    if [ "$problems" -ne 0 ]; then
        echo "owl-erase: not finished (try $attempts of $MAX_ATTEMPTS); it runs again at the next start" >&2
        exit 1
    fi

    # 8. Give the freed blocks back to the storage, so the data is gone from it
    fstrim -a >/dev/null 2>&1 || true

    # The log was erased with the rest: this is its one entry
    security_log erase ok
    rm -f "$MARKER"
    sync
    echo "owl-erase: done"
    ;;
*)
    echo "usage: owl-erase request" >&2
    exit 2
    ;;
esac
EOF
    )
    # The helper is root-owned and takes no path from its caller: the OWL
    # user and folder are written into it here
    helper_text=${helper_text//@OWL_USER@/$OWL_USER}
    helper_text=${helper_text//@REPO@/$REPO_DIR}
    printf '%s\n' "$helper_text" | install_helper owl-erase "request"
    if [[ ${PIPESTATUS[1]} -ne 0 ]]; then
        failed=1
        return
    fi
    if ! install -d -m 755 "$(dirname "$unit")" || ! cat > "$unit" <<'EOF'
# Managed by OWL tools/ce_hardening_setup.sh
[Unit]
Description=OWL erase everything (only when the owner asked for it in the app)
ConditionPathExists=/var/lib/owl/erase-pending
After=local-fs.target NetworkManager.service
Before=owl.service owl-dash.service owl-firstboot.service mosquitto.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/owl-erase run
TimeoutStartSec=600

[Install]
WantedBy=multi-user.target
EOF
    then
        echo "[ERROR] could not write ${unit#$R}" >&2
        failed=1
        return
    fi
    sys systemctl daemon-reload
    sys systemctl enable owl-erase.service >/dev/null 2>&1
    echo "[OK] Erase everything installed (/usr/local/sbin/owl-erase, owl-erase.service)"
}

# ---- The key OWL releases are signed with ---------------------------------------
# A root-owned copy of tools/release_signers, outside the repository: a software
# update runs as the OWL user and cannot change what it is checked against.
# A file put there by hand (a fork's own key) is never replaced.
release_key() {
    [[ "$ROLE" == "owl" ]] || return 0
    local source="$REPO_DIR/tools/release_signers" installed="$POLICY_DIR/allowed_signers"
    local mark="# Managed by OWL tools/ce_hardening_setup.sh (a copy of tools/release_signers)"
    local keys=""
    if [[ -f "$source" ]]; then
        keys=$(tr -d '\r' < "$source" | grep -Ev '^[[:space:]]*(#|$)' || true)
    fi
    if [[ -f "$installed" ]] && ! grep -qxF "$mark" "$installed"; then
        echo "[OK] release key: /etc/owl-release/allowed_signers was put there by hand and is kept"
        return
    fi
    if [[ -z "$keys" ]]; then
        if [[ "$FACTORY" == "1" ]]; then
            echo "[ERROR] no release key in tools/release_signers: this unit cannot check that an update is signed. Do not ship it." >&2
            failed=1
        else
            echo "[WARN] no release key in tools/release_signers: updates are installed without a signature check" >&2
        fi
        return
    fi
    if [[ -f "$installed" && "$(cat "$installed")" == "$(printf '%s\n%s' "$mark" "$keys")" ]]; then
        echo "[OK] release key already installed"
        return
    fi
    if ! printf '%s\n%s\n' "$mark" "$keys" > "$installed" || ! chmod 644 "$installed"; then
        echo "[ERROR] could not write /etc/owl-release/allowed_signers" >&2
        failed=1
        return
    fi
    sys chown root:root "$installed"
    if [[ "$FACTORY" == "1" ]]; then
        echo "[OK] release key installed: this unit installs signed releases only"
    else
        echo "[OK] release key installed: an unsigned update is installed with a warning (sudo touch /etc/owl-release/enforce-signed to refuse it)"
    fi
}

# ---- Debian security updates (factory units) ------------------------------------
# Downloaded in the background while the unit is online, installed at the next
# start. The install runs beside a normal start: the OWL does not wait for it
# (a Ute switch that is on at power-up sprays as it always has), services a
# package wants restarted are left running until the next start, and the
# install is stopped after 5 minutes and carries on at a later start.
#
# Only the Debian security archive is read. The kernel, the Wi-Fi firmware, the
# bootloader and the Hailo driver come from other archives and change only
# with an OWL release.
os_updates() {
    [[ "$FACTORY" == "1" && "$ROLE" == "owl" ]] || return 0
    local sources="$POLICY_DIR/debian-security.list" os_release="$R/etc/os-release"
    local codename="" os_id="" keyring="" key line helper_text unit
    if [[ -f "$os_release" ]]; then
        codename=$(sed -n 's/^VERSION_CODENAME=//p' "$os_release" | tr -d '"' | head -n 1)
        os_id=$(sed -n 's/^ID=//p' "$os_release" | tr -d '"' | head -n 1)
    fi
    if [[ "$os_id" != "debian" || ! "$codename" =~ ^[a-z]+$ ]]; then
        # 32-bit Raspberry Pi OS (raspbian) has no Debian security archive
        echo "[WARN] not a 64-bit Raspberry Pi OS (ID=${os_id:-unknown}): automatic security updates not set up" >&2
        return
    fi
    for key in debian-archive-keyring.pgp debian-archive-keyring.gpg; do
        if [[ -f "$R/usr/share/keyrings/$key" ]]; then
            keyring="/usr/share/keyrings/$key"
            break
        fi
    done
    line="deb ${keyring:+[signed-by=$keyring] }http://deb.debian.org/debian-security ${codename}-security main contrib non-free non-free-firmware"
    if ! printf '# Managed by OWL tools/ce_hardening_setup.sh\n%s\n' "$line" > "$sources" || ! chmod 644 "$sources"; then
        echo "[ERROR] could not write /etc/owl-release/debian-security.list" >&2
        failed=1
        return
    fi

    helper_text=$(cat <<'EOF'
#!/bin/bash
# Managed by OWL tools/ce_hardening_setup.sh. Debian security updates (3.30).
#   owl-os-updates download   while online: fetch what is waiting (nothing is installed)
#   owl-os-updates install    at start-up, beside the OWL: install what was fetched
set -u
OWL_USER="@OWL_USER@"
REPO="@REPO@"
SOURCES=/etc/owl-release/debian-security.list
STATE_DIR=/var/lib/owl
STATE="$STATE_DIR/os-updates.json"
POSTPONED="$STATE_DIR/os-updates-postponed"
SKIP="$REPO/.os_update_skip"
POLICY=/usr/sbin/policy-rc.d
POLICY_MARK="# OWL: package updates do not restart services while the OWL is running"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1

[ "$(id -u)" = "0" ] || { echo "owl-os-updates: root only" >&2; exit 1; }
[ -s "$SOURCES" ] || exit 0

# Only the Debian security archive, whatever else the unit has in its sources.
# Changed configuration files keep the OWL's version.
apt_security() {
    apt-get -y -q -o Dir::Etc::sourcelist="$SOURCES" -o Dir::Etc::sourceparts=- \
        -o APT::Get::List-Cleanup=0 -o Dpkg::Use-Pty=0 \
        -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$@"
}

waiting() {
    apt_security -s upgrade 2>/dev/null | grep -c '^Inst '
}

write_state() {
    local can=true
    [ -e "$POSTPONED" ] && can=false
    mkdir -p "$STATE_DIR"
    printf '{"pending": %s, "can_postpone": %s, "updated_at": %s}\n' "${1:-0}" "$can" "$(date +%s)" > "$STATE.new" \
        && chmod 644 "$STATE.new" && mv "$STATE.new" "$STATE"
}

security_log() {
    runuser -u "$OWL_USER" -- /usr/bin/python3 -I "$REPO/utils/security_log.py" "$@" interface=system >/dev/null 2>&1
}

case "${1:-}" in
download)
    # Never on a phone's data: wait for farm Wi-Fi or a cable
    if nmcli -t -f NAME connection show --active 2>/dev/null | grep -qxF 'owl-phone-internet'; then exit 0; fi
    # Offline is the normal case in a paddock: say nothing, try again tomorrow
    apt_security update >/dev/null 2>&1 || exit 0
    apt_security --download-only upgrade >/dev/null 2>&1 || true
    write_state "$(waiting)"
    ;;
install)
    # A policy file of ours left by a power cut
    if [ -f "$POLICY" ] && grep -qF "$POLICY_MARK" "$POLICY"; then rm -f "$POLICY"; fi
    before=$(waiting)
    if [ "${before:-0}" -eq 0 ]; then
        write_state 0
        exit 0
    fi
    # "Not next time" in the app: once. The start after that installs.
    if [ -e "$SKIP" ]; then
        rm -f "$SKIP"
        if [ ! -e "$POSTPONED" ]; then
            : > "$POSTPONED"
            write_state "$before"
            security_log os_update ok action=postponed waiting="$before"
            exit 0
        fi
    fi
    # Services a package wants restarted keep running until the next start
    if [ ! -e "$POLICY" ]; then
        printf '#!/bin/sh\n%s\nexit 101\n' "$POLICY_MARK" > "$POLICY" && chmod 755 "$POLICY"
        trap 'grep -qF "$POLICY_MARK" "$POLICY" 2>/dev/null && rm -f "$POLICY"' EXIT
    fi
    # A run cut off by a power loss or the time limit left packages half done
    dpkg --configure -a --force-confdef --force-confold >/dev/null 2>&1 || true
    # From the local cache: no network is needed, and none is used
    apt_security --no-download --ignore-missing upgrade >/dev/null 2>&1
    result=$?
    after=$(waiting)
    rm -f "$POSTPONED"
    write_state "${after:-0}"
    if [ "$result" -eq 0 ]; then
        security_log os_update ok installed=$(( before - ${after:-0} )) waiting="${after:-0}"
    else
        security_log os_update failed installed=$(( before - ${after:-0} )) waiting="${after:-0}"
    fi
    exit 0
    ;;
*)
    echo "usage: owl-os-updates download|install" >&2
    exit 2
    ;;
esac
EOF
    )
    helper_text=${helper_text//@OWL_USER@/$OWL_USER}
    helper_text=${helper_text//@REPO@/$REPO_DIR}
    if ! install -d -m 755 "$R/usr/local/sbin" "$R/etc/systemd/system" \
        || ! printf '%s\n' "$helper_text" > "$R/usr/local/sbin/owl-os-updates" \
        || ! chmod 755 "$R/usr/local/sbin/owl-os-updates"; then
        echo "[ERROR] could not write /usr/local/sbin/owl-os-updates" >&2
        failed=1
        return
    fi
    sys chown root:root "$R/usr/local/sbin/owl-os-updates"

    unit="$R/etc/systemd/system"
    # No Before=/After= against owl.service on purpose: the OWL never waits
    # for this. TimeoutStartSec is the 5 minute limit.
    if ! cat > "$unit/owl-os-updates.service" <<'EOF' || ! cat > "$unit/owl-os-updates-download.service" <<'EOF2' || ! cat > "$unit/owl-os-updates-download.timer" <<'EOF3'
# Managed by OWL tools/ce_hardening_setup.sh
[Unit]
Description=OWL: install downloaded Debian security updates (beside a normal start)
ConditionPathExists=/etc/owl-release/debian-security.list
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/owl-os-updates install
TimeoutStartSec=300
Nice=15
IOSchedulingClass=idle
CPUWeight=20

[Install]
WantedBy=multi-user.target
EOF
# Managed by OWL tools/ce_hardening_setup.sh
[Unit]
Description=OWL: download Debian security updates (nothing is installed)
ConditionPathExists=/etc/owl-release/debian-security.list
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/owl-os-updates download
TimeoutStartSec=1800
Nice=19
IOSchedulingClass=idle
CPUWeight=10
EOF2
# Managed by OWL tools/ce_hardening_setup.sh
[Unit]
Description=OWL: look for Debian security updates when online

[Timer]
OnBootSec=15min
OnUnitActiveSec=6h
RandomizedDelaySec=10min

[Install]
WantedBy=timers.target
EOF3
    then
        echo "[ERROR] could not write the owl-os-updates units" >&2
        failed=1
        return
    fi
    sys systemctl daemon-reload
    # Enabled, not started: the timer first runs after the next start. Started
    # here it would fire at once on a unit that has been up a while, and its
    # download would hold the package manager while setup still needs it.
    sys systemctl enable owl-os-updates.service owl-os-updates-download.timer >/dev/null 2>&1
    if [[ -z "$keyring" ]]; then
        echo "[WARN] no Debian archive keyring found under /usr/share/keyrings: check that 'apt-get update' accepts the security archive" >&2
    fi
    echo "[OK] Debian security updates: downloaded when online, installed at the next start (${codename}-security only)"
}

# ---- owl.service: the lines only a full install writes --------------------------
# A unit first installed before 3.27 has a service file without the roll-back
# check before a start and without "relay pins low after any exit", and a
# software update never rewrites that file. Added in place, so the unit's own
# user and paths stay. The OWL is not restarted: a unit may be spraying. The
# lines apply from its next start.
owl_service_lines() {
    [[ "$ROLE" == "owl" ]] || return 0
    local unit="$R/etc/systemd/system/owl.service" added=""
    [[ -f "$unit" ]] && grep -q '^ExecStart=' "$unit" || return 0
    # The path goes into sed as text: \, & and | would be read as commands
    local repo
    repo="$(printf '%s' "$REPO_DIR" | sed 's/[\\&|]/\\&/g')"
    if ! grep -q 'tools/update_guard.py' "$unit"; then
        sed -i "0,/^ExecStart=/s|^ExecStart=|ExecStartPre=-/usr/bin/python3 -I $repo/tools/update_guard.py\nExecStart=|" "$unit" \
            && added="update check before a start"
    fi
    if ! grep -q 'tools/relays_off.py' "$unit"; then
        sed -i "/^ExecStart=/a ExecStopPost=-/usr/bin/python3 -I $repo/tools/relays_off.py" "$unit" \
            && added="${added:+$added, }relays off after any exit"
    fi
    if ! grep -q 'tools/update_guard.py' "$unit" || ! grep -q 'tools/relays_off.py' "$unit"; then
        echo "[ERROR] could not bring ${unit#$R} up to date" >&2
        failed=1
        return
    fi
    if [[ -n "$added" ]]; then
        sys systemctl daemon-reload
        echo "[OK] owl.service brought up to date ($added); applies from the next start of the OWL"
    else
        echo "[OK] owl.service is up to date"
    fi
}

# ---- The system journal survives a restart (SSH logins are recorded there) -----
journal_persistent() {
    [[ "$ROLE" == "owl" ]] || return 0
    local dropin="$R/etc/systemd/journald.conf.d/60-owl.conf"
    local wanted
    wanted=$(printf '%s\n' \
        '# Managed by OWL tools/ce_hardening_setup.sh' \
        '# Kept on disk, so SSH logins and service starts can still be read after a' \
        '# restart. Capped: the storage is for recordings.' \
        '[Journal]' \
        'Storage=persistent' \
        'SystemMaxUse=50M' \
        'SystemKeepFree=200M')
    if [[ -f "$dropin" && "$(cat "$dropin")" == "$wanted" ]]; then
        echo "[OK] system journal already kept on disk (50 MB at most)"
        return
    fi
    if ! install -d -m 755 "$(dirname "$dropin")" || ! printf '%s\n' "$wanted" > "$dropin" || ! chmod 644 "$dropin"; then
        echo "[ERROR] could not write ${dropin#$R}" >&2
        failed=1
        return
    fi
    sys systemctl restart systemd-journald >/dev/null 2>&1 || true
    echo "[OK] system journal kept on disk (50 MB at most)"
}

# ---- Rig broker login (in-cab controller, 3.30) --------------------------------
# The controller's broker can ask every OWL for a login. Each OWL gets its own
# (name = its device id) when it joins the rig; the controller dashboard makes
# it through this helper, the only part that needs root. [MQTT] require_login
# in CONTROLLER.ini decides whether a login is asked for: the dashboard applies
# it when it starts. Off, the broker is as open as before 3.30.
broker_login() {
    [[ "$ROLE" == "controller" ]] || return 0
    install_helper owl-broker-login "add remove" <<'EOF' || return
#!/bin/bash
# Managed by OWL tools/ce_hardening_setup.sh. Logins of the rig's broker
# (mosquitto on this controller). One word; names and passwords come on
# standard input, never on the command line of this helper:
#   add      two lines, a name and a password: makes or replaces that login
#   remove   one line, a name
#   on       every client must log in
#   off      anyone on the rig network may connect
set -u
PASSWD=/etc/mosquitto/owl_passwd
CONF=/etc/mosquitto/conf.d/owl_controller.conf
NAME='^[a-z0-9][a-z0-9-]{0,62}$'
PASSWORD='^[a-f0-9]{32,64}$'

secure() { chown mosquitto:mosquitto "$PASSWD" && chmod 600 "$PASSWD"; }
reload() { systemctl reload mosquitto >/dev/null 2>&1 || systemctl restart mosquitto; }
current() { grep -q '^allow_anonymous false' "$CONF" 2>/dev/null && echo on || echo off; }

# $1 = true (open) or false (login needed). A broker that does not come back
# with the new settings takes the whole rig off the screen, so the old
# settings go back in.
switch() {
    cp -p "$CONF" "$CONF.before" 2>/dev/null
    {
        echo "# OWL Controller MQTT Configuration"
        echo "# Managed by owl-broker-login. Change [MQTT] require_login in"
        echo "# CONTROLLER.ini and run tools/ce_hardening_setup.sh --controller, not this file."
        echo "allow_anonymous $1"
        [ "$1" = false ] && echo "password_file $PASSWD"
        echo "listener 1883 0.0.0.0"
    } > "$CONF.new" && mv "$CONF.new" "$CONF" || exit 1
    systemctl restart mosquitto
    sleep 1
    if ! systemctl is-active --quiet mosquitto; then
        [ -e "$CONF.before" ] && mv "$CONF.before" "$CONF" && systemctl restart mosquitto
        echo "broker_did_not_start" >&2
        exit 1
    fi
    rm -f "$CONF.before"
}

case "${1:-}" in
    add)
        IFS= read -r name || exit 2
        IFS= read -r password || [ -n "${password:-}" ] || exit 2
        [[ "$name" =~ $NAME && "$password" =~ $PASSWORD ]] || exit 2
        [ -e "$PASSWD" ] || : > "$PASSWD" || exit 1
        mosquitto_passwd -b "$PASSWD" "$name" "$password" >/dev/null || exit 1
        secure || exit 1
        reload
        ;;
    remove)
        IFS= read -r name || [ -n "${name:-}" ] || exit 2
        [[ "$name" =~ $NAME ]] || exit 2
        # The controller is a client of its own broker
        [ "$name" = controller ] && exit 2
        [ -e "$PASSWD" ] || exit 0
        mosquitto_passwd -D "$PASSWD" "$name" >/dev/null 2>&1
        secure || exit 1
        reload
        ;;
    on)
        # Without its own login the controller would lock itself out
        if ! grep -q '^controller:' "$PASSWD" 2>/dev/null; then
            echo "no_controller_login" >&2
            exit 3
        fi
        [ "$(current)" = on ] || switch false
        ;;
    off)
        [ "$(current)" = off ] || switch true
        ;;
    *)
        echo "usage: owl-broker-login add|remove|on|off" >&2
        exit 2
        ;;
esac
EOF
    echo "[OK] rig broker login helper installed (/usr/local/sbin/owl-broker-login)"

    if [[ ! -f "$CONTROLLER_INI" ]] || ! grep -q '^\[MQTT\]' "$CONTROLLER_INI"; then
        echo "[WARN] CONTROLLER.ini has no [MQTT] section yet: run the controller setup, then this again"
        return
    fi
    # The controller logs in to its own broker like any OWL. Its password
    # lives in CONTROLLER.ini beside the rest of its broker settings.
    local password tmp want=off
    password="$(ini_get "$CONTROLLER_INI" MQTT broker_password)"
    if [[ ! "$password" =~ ^[a-f0-9]{32,64}$ ]]; then
        password="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
        tmp=$(mktemp) || { failed=1; return; }
        # cat into the file, not mv over it: its owner and mode stay as they are
        if [[ "$password" =~ ^[a-f0-9]{32}$ ]] && awk -v line="broker_password = $password" '
                /^\[/ { in_mqtt = ($0 == "[MQTT]"); print; if (in_mqtt) print line; next }
                in_mqtt && /^broker_password[ \t]*=/ { next }
                { print }' "$CONTROLLER_INI" > "$tmp" && cat "$tmp" > "$CONTROLLER_INI"; then
            chmod o-rwx "$CONTROLLER_INI" 2>/dev/null || true
        else
            rm -f "$tmp"
            echo "[ERROR] could not give the controller its own broker login" >&2
            failed=1
            return
        fi
        rm -f "$tmp"
    fi
    if ! printf '%s\n%s\n' controller "$password" | sys /usr/local/sbin/owl-broker-login add; then
        echo "[ERROR] could not store the controller's broker login" >&2
        failed=1
        return
    fi
    [[ "$(ini_get "$CONTROLLER_INI" MQTT require_login | tr 'A-Z' 'a-z')" =~ ^(true|yes|on|1)$ ]] && want=on
    if ! sys /usr/local/sbin/owl-broker-login "$want"; then
        echo "[ERROR] could not set the rig broker login to $want" >&2
        failed=1
        return
    fi
    if [[ "$want" == "on" ]]; then
        echo "[OK] rig broker: every OWL must log in ([MQTT] require_login = True)"
    else
        echo "[OK] rig broker: open to the rig network ([MQTT] require_login = True asks OWLs to log in)"
    fi
}

unit_kind
clean_summary_file
block_forwarding
gps_tcp_port
ssh_lockout
bluetooth_off
ssh_switch_helper
erase_helper
release_key
os_updates
owl_service_lines
journal_persistent
broker_login

if [[ "$reboot_needed" == "1" ]]; then
    echo "[INFO] restart the OWL for the boot configuration change to take effect"
fi
exit "$failed"
