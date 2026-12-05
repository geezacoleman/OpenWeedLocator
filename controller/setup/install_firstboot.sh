#!/bin/bash
# OWL first-boot setup — arm / disarm script
#
# Usage (run with sudo on the OWL):
#   sudo bash install_firstboot.sh --arm            # default: enter setup mode on next boot
#   sudo bash install_firstboot.sh --disarm         # remove all first-boot surface
#   sudo bash install_firstboot.sh --camera-config  # only write the CM camera
#                                                   # overlay to config.txt
#                                                   # (exit 2 = changed, reboot needed)
#   sudo bash install_firstboot.sh --gps-config     # CM5 carrier boot config: nRF9151
#                                                   # (UART3 + power, also applied now)
#                                                   # + external Wi-Fi antenna (ant2,
#                                                   # next boot) (exit 2 = changed)
#   sudo bash install_firstboot.sh --cloud-helper   # only the root-owned cloud
#                                                   # provisioning helper (also run
#                                                   # by --arm and by setup.sh)
#
# Arming:
#   - installs + enables owl-firstboot.service (ConditionPathExists gated)
#   - touches the flag on the FAT boot partition (re-armable from any PC,
#     same idea as Raspberry Pi's `ssh` flag file)
#   - opens the setup API port in ufw and advertises _owl-setup._tcp via avahi
#
# The service tears most of this down itself when setup finishes; --disarm
# exists for image prep mistakes and bench testing.
#
# Error handling convention (matches owl_setup.sh / controller/shared/setup.sh):
# no `set -e` — each required step is checked explicitly and aborts BEFORE the
# flag is touched, so a failed arm never leaves a unit that boots into a
# broken setup mode. The flag touch is deliberately the last step.

GREEN='\033[0;32m'
RED='\033[0;31m'
ORANGE='\033[0;33m'
NC='\033[0m'
TICK="${GREEN}[OK]${NC}"
CROSS="${RED}[FAIL]${NC}"

FLAG_PATH="/boot/firmware/owl-firstboot.flag"
SETUP_PORT=8088

# Production camera sensor (Arducam IMX296 global shutter). Compute Modules
# have NO camera autodetection — the stock camera_auto_detect=1 silently does
# nothing on CM5, so the sensor overlay must be loaded explicitly in
# config.txt or a fresh flash never finds the camera (no error, no I2C bus).
# If the shipped sensor ever changes, update this AND CAMERA_SENSOR in
# firstboot_state.py to match.
CAMERA_OVERLAY="imx296"

# nRF9151 modem on the production CM5 carrier: UART3 on GPIO 8/9 (TX/RX only,
# /dev/ttyAMA3) and its power switch on GPIO 26 (5G_ENABLE, which drives the
# load switches for the modem's VDD and VDD_GPIO rails). Never add ctsrts:
# GPIO 10/11 are output channels on this carrier, not RTS/CTS.
GPS_UART_OVERLAY="uart3-pi5"
GPS_UART_DEV="/dev/ttyAMA3"
GPS_POWER_GPIO=26
BOOT_CONFIG="/boot/firmware/config.txt"
# This unit's own setup hotspot password (3.30): random, root-only, on the
# claim card. Never one that two units share. See ensure_setup_password.
SETUP_PSK_FILE="/etc/owl-identity/setup_psk"
AVAHI_FILE="/etc/avahi/services/owl-setup.service"
UNIT_DEST="/etc/systemd/system/owl-firstboot.service"
FALLBACK_UNIT_DEST="/etc/systemd/system/owl-firstboot-fallback.service"
SUDOERS_FILE="/etc/sudoers.d/96-owl-firstboot"
REARM_HELPER="/usr/local/sbin/owl-firstboot-arm"
# Cloud provisioning from the phone app (OWL trust chain MVP): the setup API
# and the dashboard hand the Noktura bridge credential to this root-owned
# helper, which runs a ROOT-OWNED COPY of owl_cloud_provision.sh. Kept after
# --disarm: the dashboard's /api/settings/cloud/provision uses it post-setup.
CLOUD_HELPER="/usr/local/sbin/owl-cloud-provision"
CLOUD_SUDOERS_FILE="/etc/sudoers.d/95-owl-cloud-provision"
CLOUD_LIB_DIR="/usr/local/lib/owl"
CLOUD_SCRIPT_COPY="${CLOUD_LIB_DIR}/owl_cloud_provision.sh"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWL_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ $EUID -ne 0 ]]; then
    echo -e "${CROSS} Run with sudo: sudo bash $0 [--arm|--disarm]"
    exit 1
fi

# The non-root user that owns the OWL install (for sudoers + venv). The repo
# owner is authoritative: setup.sh calls this as root with no SUDO_USER.
CURRENT_USER="$(stat -c %U "${OWL_DIR}" 2>/dev/null || true)"
if [[ -z "$CURRENT_USER" || "$CURRENT_USER" == "root" ]]; then
    CURRENT_USER="${SUDO_USER:-$(logname 2>/dev/null || echo owl)}"
fi
VENV_BIN="/home/${CURRENT_USER}/.virtualenvs/owl/bin"

MODE="${1:---arm}"

configure_camera() {
    # Write the CM camera overlay config to config.txt. Idempotent — re-runs
    # never stack lines. Returns:
    #   0  nothing to do (already configured, or board has autodetect)
    #   1  error (conflicting overlay / config.txt unwritable) — do not ship
    #   2  config.txt changed — camera appears after the next reboot
    #
    # Hardened against non-CM boards: on a Pi 4/5 camera_auto_detect works
    # and forcing overlay lines can fight it, so anything that is not a
    # Compute Module is skipped with a warning.
    local model=""
    if [[ -r /proc/device-tree/model ]]; then
        model=$(tr -d '\0' < /proc/device-tree/model)
    fi
    if [[ "$model" != *"Compute Module"* ]]; then
        echo -e "${ORANGE}[WARN] '${model:-unknown board}' is not a Compute Module —"
        echo -e "       skipping camera overlay config (autodetect handles the"
        echo -e "       camera on this board; forced overlays are CM-only).${NC}"
        return 0
    fi
    if [[ ! -f "$BOOT_CONFIG" ]]; then
        echo -e "${CROSS} ${BOOT_CONFIG} not found — cannot configure the CM camera."
        return 1
    fi

    # Never stack a second sensor overlay: IMX296 and IMX477 both sit at I2C
    # 0x1a and their device-tree nodes collide when loaded on the same port.
    local other
    other=$(grep -E '^dtoverlay=(imx[0-9]+|ov[0-9]+|arducam)' "$BOOT_CONFIG" \
            | grep -v "^dtoverlay=${CAMERA_OVERLAY}\b" || true)
    if [[ -n "$other" ]]; then
        echo -e "${CROSS} ${BOOT_CONFIG} already loads a different camera overlay:"
        echo "$other" | sed 's/^/        /'
        echo -e "        Two sensor overlays on one CSI port collide at I2C 0x1a."
        echo -e "        Remove the old overlay, then re-run."
        return 1
    fi

    local changed=0

    # Flip the stock autodetect line IN PLACE (never append a duplicate) —
    # on CMs it does nothing except mislead whoever reads the file next.
    if grep -qE '^camera_auto_detect=' "$BOOT_CONFIG"; then
        if ! grep -qE '^camera_auto_detect=0$' "$BOOT_CONFIG"; then
            if ! sed -i 's/^camera_auto_detect=.*/camera_auto_detect=0/' "$BOOT_CONFIG"; then
                echo -e "${CROSS} Could not edit ${BOOT_CONFIG}."
                return 1
            fi
            changed=1
        fi
    fi

    # Appended once, marked so re-runs skip it. The trailing [all] header
    # guarantees the lines are active regardless of which section the file
    # happens to end in (anything under e.g. [pi4] is silently ignored).
    local marker="# OWL camera (${CAMERA_OVERLAY}) — added by install_firstboot.sh"
    if ! grep -qF "$marker" "$BOOT_CONFIG"; then
        {
            echo ""
            echo "[all]"
            echo "$marker"
            # Only if the file had no autodetect line at all to flip above
            grep -qE '^camera_auto_detect=' "$BOOT_CONFIG" || echo "camera_auto_detect=0"
            # Both ports on purpose: the unused one fails silently, so the
            # camera works whichever CSI connector it is plugged into. Only
            # safe because both lines load the SAME sensor.
            echo "dtoverlay=${CAMERA_OVERLAY}"
            echo "dtoverlay=${CAMERA_OVERLAY},cam0"
            # Expose the camera I2C buses as /dev/i2c-* for field debugging
            # with i2cdetect (sensor should ACK at 0x1a)
            echo "dtparam=i2c_csi_dsi=on"
            echo "dtparam=i2c_csi_dsi0=on"
        } >> "$BOOT_CONFIG"
        if [[ $? -ne 0 ]]; then
            echo -e "${CROSS} Could not append to ${BOOT_CONFIG}."
            return 1
        fi
        changed=1
    fi

    if [[ "$changed" == "1" ]]; then
        echo -e "${TICK} CM camera config written to ${BOOT_CONFIG} (${CAMERA_OVERLAY}, both ports)"
        echo -e "${ORANGE}[WARN] The camera cannot appear until the next reboot.${NC}"
        return 2
    fi
    echo -e "${TICK} CM camera config already present in ${BOOT_CONFIG}"
    return 0
}

configure_gps_uart() {
    # Write the nRF9151 modem boot config and apply it for this session, plus
    # the CM5 external Wi-Fi antenna (boot-time only, from the next boot).
    # Idempotent: each line is added only if missing. Returns:
    #   0  nothing to do (already configured, or not a CM5)
    #   1  error (config.txt missing or unwritable)
    #   2  config.txt changed (applied now as well; boot-time from next boot)
    local model=""
    if [[ -r /proc/device-tree/model ]]; then
        model=$(tr -d '\0' < /proc/device-tree/model)
    fi
    if [[ "$model" != *"Compute Module 5"* ]]; then
        echo -e "${ORANGE}[WARN] '${model:-unknown board}' is not a Compute Module 5 -"
        echo -e "       skipping nRF9151 boot config (production CM5 carrier only).${NC}"
        return 0
    fi
    if [[ ! -f "$BOOT_CONFIG" ]]; then
        echo -e "${CROSS} ${BOOT_CONFIG} not found - cannot configure the nRF9151 modem."
        return 1
    fi

    local changed=0

    # A ctsrts variant grabs GPIO 10/11, which are output channels here.
    if grep -qE "^dtoverlay=${GPS_UART_OVERLAY},ctsrts" "$BOOT_CONFIG"; then
        if ! sed -i "s/^dtoverlay=${GPS_UART_OVERLAY},ctsrts.*/dtoverlay=${GPS_UART_OVERLAY}/" "$BOOT_CONFIG"; then
            echo -e "${CROSS} Could not edit ${BOOT_CONFIG}."
            return 1
        fi
        changed=1
    fi

    local need_overlay=1 need_power=1
    grep -qE "^dtoverlay=${GPS_UART_OVERLAY}[[:space:]]*$" "$BOOT_CONFIG" && need_overlay=0
    grep -qE "^gpio=${GPS_POWER_GPIO}=op,dh[[:space:]]*$" "$BOOT_CONFIG" && need_power=0

    if [[ "$need_overlay" == "1" || "$need_power" == "1" ]]; then
        {
            echo ""
            echo "[all]"
            echo "# OWL nRF9151 modem (UART3 + power on GPIO ${GPS_POWER_GPIO}) - added by install_firstboot.sh"
            if [[ "$need_overlay" == "1" ]]; then
                echo "dtoverlay=${GPS_UART_OVERLAY}"
            fi
            if [[ "$need_power" == "1" ]]; then
                echo "gpio=${GPS_POWER_GPIO}=op,dh"
            fi
        } >> "$BOOT_CONFIG"
        if [[ $? -ne 0 ]]; then
            echo -e "${CROSS} Could not append to ${BOOT_CONFIG}."
            return 1
        fi
        changed=1
    fi

    # Every production CM5 ships with an antenna on its u.FL socket, but the
    # module stays on its PCB antenna (weak inside the enclosure) unless
    # dtparam=ant2 is set. A later ant1/noant line would win, so it is
    # commented out. The switch is a boot-time GPIO hog: no live apply.
    if grep -qE "^dtparam=(ant1|noant)" "$BOOT_CONFIG"; then
        if ! sed -i -E "s/^dtparam=(ant1|noant)/#&/" "$BOOT_CONFIG"; then
            echo -e "${CROSS} Could not edit ${BOOT_CONFIG}."
            return 1
        fi
        changed=1
    fi
    if ! grep -qE "^dtparam=ant2[[:space:]]*$" "$BOOT_CONFIG"; then
        {
            echo ""
            echo "[all]"
            echo "# OWL Wi-Fi external antenna (CM5 u.FL socket) - added by install_firstboot.sh"
            echo "dtparam=ant2"
        } >> "$BOOT_CONFIG"
        if [[ $? -ne 0 ]]; then
            echo -e "${CROSS} Could not append to ${BOOT_CONFIG}."
            return 1
        fi
        changed=1
    fi

    # Apply now too, so the modem can be checked without a reboot. A boot-time
    # ctsrts overlay can't be unloaded here; the edit above fixes it on reboot.
    [[ -e "$GPS_UART_DEV" ]] || dtoverlay "$GPS_UART_OVERLAY" 2>/dev/null
    if command -v pinctrl >/dev/null 2>&1; then
        pinctrl set "$GPS_POWER_GPIO" op dh
    fi

    if [[ "$changed" == "1" ]]; then
        echo -e "${TICK} CM5 boot config written to ${BOOT_CONFIG} (${GPS_UART_OVERLAY}, gpio=${GPS_POWER_GPIO}=op,dh, dtparam=ant2)"
        echo -e "${ORANGE}[INFO] The modem is powered now; the external Wi-Fi antenna switches over on the next boot.${NC}"
        return 2
    fi
    echo -e "${TICK} CM5 boot config already present in ${BOOT_CONFIG} (modem + external Wi-Fi antenna)"
    return 0
}

find_hotspot_connection() {
    # First wifi connection profile in AP mode
    while IFS=: read -r name type; do
        if [[ "$type" == *wireless* ]]; then
            mode=$(nmcli -t -f 802-11-wireless.mode con show "$name" 2>/dev/null | cut -d: -f2)
            if [[ "$mode" == "ap" ]]; then
                echo "$name"
                return 0
            fi
        fi
    done < <(nmcli -t -f NAME,TYPE con show)
    return 1
}

# Serial-derived hotspot name, matching controller/shared/setup.sh
# default_ssid() and the device_serial the firmware reports to the app.
serial_ssid() {
    local serial suffix
    serial=$(awk -F': ' '/^Serial/ {print $2}' /proc/cpuinfo 2>/dev/null | tr -d ' \t')
    if [[ -z "$serial" || "$serial" =~ ^0+$ ]]; then
        serial=$(cat /etc/machine-id 2>/dev/null)
    fi
    suffix=$(printf '%s' "$serial" | tail -c 4 | tr '[:lower:]' '[:upper:]')
    if [[ -n "$suffix" && ${#suffix} -eq 4 ]]; then
        echo "OWL-${suffix}"
        return 0
    fi
    return 1
}

install_cloud_helper() {
    # Root-owned cloud provisioning helper + sudoers entry. Security:
    # sudoers may only ever reach root-owned files. The
    # helper used to exec the REPO's owl_cloud_provision.sh, which the owl user
    # owns, so editing that file gave root. It now runs a copy installed here,
    # root:root 0755 in ${CLOUD_LIB_DIR}. Updates to the repo script reach the
    # copy only when an administrator re-runs this (owl_update.sh cannot,
    # deliberately: it runs as the owl user).
    #
    # The helper reads the credential on stdin (JSON line, then the password
    # line) so the secret never appears in argv or the journal, validates every
    # field with the shapes owl_cloud_provision.sh accepts, and passes
    # OWL_USER / OWL_REPO_DIR so credentials and CONTROLLER.ini ownership belong
    # to the install user even when the caller is the root setup service.
    install -d -m 755 -o root -g root "${CLOUD_LIB_DIR}" || return 1
    install -m 755 -o root -g root "${OWL_DIR}/owl_cloud_provision.sh" "${CLOUD_SCRIPT_COPY}" || return 1

    # Unquoted heredoc: ${CURRENT_USER}, ${OWL_DIR}, ${CLOUD_SCRIPT_COPY} are
    # baked in now; every \$ is the helper's own runtime variable.
    cat > "${CLOUD_HELPER}" <<EOF || return 1
#!/bin/bash
# Created by install_firstboot.sh --cloud-helper. Connects this OWL to Noktura.
# stdin: line 1 = JSON {"broker_host","broker_port","device_id","username","portal_url","storage_host"}
#        line 2 = bridge password
set -euo pipefail
IFS= read -r meta || exit 2
IFS= read -r password || exit 2
[[ -n "\$password" && \${#password} -ge 16 && \${#password} -le 128 ]] || { echo "bad password length" >&2; exit 2; }
field() { printf '%s' "\$meta" | python3 -c 'import json,sys; d=json.load(sys.stdin); v=d.get(sys.argv[1],""); print(v if isinstance(v,str) or (isinstance(v,int) and not isinstance(v,bool)) else "")' "\$1"; }
host=\$(field broker_host); port=\$(field broker_port); dev=\$(field device_id); user=\$(field username)
portal=\$(field portal_url); storage=\$(field storage_host)
[[ "\$host" =~ ^[A-Za-z0-9.-]{3,253}\$ ]] || { echo "bad broker_host" >&2; exit 2; }
[[ "\$port" =~ ^[0-9]{1,5}\$ ]] && (( port >= 1 && port <= 65535 )) || { echo "bad broker_port" >&2; exit 2; }
[[ "\$dev" =~ ^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]\$ ]] || { echo "bad device_id" >&2; exit 2; }
[[ "\$user" == "\$dev" ]] || { echo "username must equal device_id" >&2; exit 2; }
[[ -z "\$portal" || "\$portal" =~ ^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._/-]*)?\$ ]] || { echo "bad portal_url" >&2; exit 2; }
[[ -z "\$storage" || "\$storage" =~ ^[a-z0-9.-]{3,253}\$ ]] || { echo "bad storage_host" >&2; exit 2; }
tmp=\$(mktemp /run/owl-cloud-pw.XXXXXX)
# No exec below: the trap must run so the password file never outlives this call.
trap 'rm -f "\$tmp"' EXIT
chmod 600 "\$tmp"
printf '%s' "\$password" > "\$tmp"
args=(--host "\$host" --port "\$port" --device-id "\$dev" --username "\$user" --password-file "\$tmp" --system-ca)
[[ -n "\$portal" ]] && args+=(--portal-url "\$portal")
[[ -n "\$storage" ]] && args+=(--storage-host "\$storage")
OWL_USER="${CURRENT_USER}" OWL_REPO_DIR="${OWL_DIR}" /bin/bash "${CLOUD_SCRIPT_COPY}" "\${args[@]}"
EOF
    chown root:root "${CLOUD_HELPER}" || return 1
    chmod 755 "${CLOUD_HELPER}" || return 1

    local sudoers_tmp
    sudoers_tmp=$(mktemp)
    cat > "${sudoers_tmp}" <<EOF
# Allow the OWL setup service and dashboard to connect this unit to the cloud
${CURRENT_USER} ALL=(root) NOPASSWD: ${CLOUD_HELPER}
EOF
    if ! visudo -cf "${sudoers_tmp}" >/dev/null 2>&1; then
        rm -f "${sudoers_tmp}"
        echo -e "${CROSS} generated cloud sudoers entry failed validation"
        return 1
    fi
    install -m 440 -o root -g root "${sudoers_tmp}" "${CLOUD_SUDOERS_FILE}" || { rm -f "${sudoers_tmp}"; return 1; }
    rm -f "${sudoers_tmp}"
    echo -e "${TICK} root-owned cloud helper (${CLOUD_HELPER} -> ${CLOUD_SCRIPT_COPY}) + sudoers entry"
}

ensure_setup_password() {
    # Sets SETUP_PSK to this unit's setup hotspot password, making one when
    # the unit has none (SETUP_PSK_NEW=1). The file is root-only and is what
    # re-arming and erase put back on the hotspot, so no code path ever needs
    # a password that is the same on two units. The factory tool may write
    # the file before this runs; then it is used exactly as it is.
    #
    # Made here: three groups of four from an alphabet with no look-alike
    # characters (no i, l, o, 0, 1), about 59 bits.
    SETUP_PSK=""
    SETUP_PSK_NEW=0
    if [[ -s "$SETUP_PSK_FILE" ]]; then
        SETUP_PSK=$(head -n 1 "$SETUP_PSK_FILE" | tr -d '\r\n')
        if [[ ${#SETUP_PSK} -ge 8 && ${#SETUP_PSK} -le 63 ]]; then
            return 0
        fi
        echo -e "${CROSS} ${SETUP_PSK_FILE} does not hold a Wi-Fi password (8 to 63 characters)."
        echo -e "        Delete it to have a new one made, then run this again."
        SETUP_PSK=""
        return 1
    fi
    local chars
    chars=$(LC_ALL=C tr -dc 'abcdefghjkmnpqrstuvwxyz23456789' < /dev/urandom | head -c 12)
    if [[ ${#chars} -ne 12 ]]; then
        echo -e "${CROSS} Could not make a setup password."
        return 1
    fi
    local dir
    dir=$(dirname "$SETUP_PSK_FILE")
    if [[ ! -d "$dir" ]]; then
        install -d -m 755 -o root -g root "$dir" || return 1
    fi
    # Written under a 077 umask and moved into place: never readable by
    # anyone but root, never half-written
    if ! (umask 077 && printf '%s\n' "${chars:0:4}-${chars:4:4}-${chars:8:4}" > "${SETUP_PSK_FILE}.new") \
            || ! mv -f "${SETUP_PSK_FILE}.new" "$SETUP_PSK_FILE"; then
        rm -f "${SETUP_PSK_FILE}.new"
        echo -e "${CROSS} Could not write ${SETUP_PSK_FILE}."
        return 1
    fi
    chown root:root "$SETUP_PSK_FILE" 2>/dev/null || true
    chmod 600 "$SETUP_PSK_FILE"
    SETUP_PSK="${chars:0:4}-${chars:4:4}-${chars:8:4}"
    SETUP_PSK_NEW=1
}

show_setup_card() {
    # What a claim card carries, for a self-built OWL: the hotspot name, the
    # setup password and the Wi-Fi QR code the OWL app scans, in the terminal
    # and as a picture to print. Never on a unit sold by Noktura: its
    # password is on the card in the box and is not shown anywhere.
    local hotspot="$1" ssid payload png
    [[ "${OWL_FACTORY:-0}" != "1" && ! -f /etc/owl-release/factory ]] || return 0
    ssid=$(nmcli -g 802-11-wireless.ssid con show "$hotspot" 2>/dev/null | head -n 1)
    ssid="${ssid:-$hotspot}"
    payload="WIFI:T:WPA;S:$(printf '%s' "$ssid" | sed 's/[\\;,:"]/\\&/g');P:$(printf '%s' "$SETUP_PSK" | sed 's/[\\;,:"]/\\&/g');;"
    echo -e "${ORANGE}       Setup hotspot:  ${ssid}"
    echo -e "       Setup password: ${SETUP_PSK}${NC}"
    if ! command -v qrencode >/dev/null 2>&1; then
        echo -e "       No QR code: sudo apt install qrencode"
        return 0
    fi
    qrencode -t ANSIUTF8 -m 2 "$payload"
    png="/home/${CURRENT_USER}/owl-setup-card.png"
    if (umask 077 && qrencode -o "$png" -s 8 -m 4 "$payload") 2>/dev/null; then
        chown "${CURRENT_USER}:" "$png" 2>/dev/null || true
        echo -e "       QR code saved: ${png}"
    fi
    echo -e "       Scan it in the OWL app, or type the password."
    echo -e "       Show it again: sudo bash $(readlink -f "$0") --setup-password"
}

arm() {
    echo -e "${GREEN}[INFO] Arming first-boot setup mode...${NC}"

    # 1. Preconditions FIRST — arming without a hotspot profile would boot
    # the unit into a crash-looping setup service with no AP for the phone
    # to join, and there is no self-service recovery from that.
    HOTSPOT=$(find_hotspot_connection || true)
    if [[ -z "$HOTSPOT" ]]; then
        echo -e "${CROSS} No AP-mode connection found. Run controller/shared/setup.sh"
        echo -e "        (standalone mode) first to create the OWL hotspot,"
        echo -e "        then re-run this script. Nothing was changed."
        exit 1
    fi
    if [[ "$HOTSPOT" != OWL-* ]]; then
        echo -e "${ORANGE}[WARN] Hotspot SSID '$HOTSPOT' does not start with 'OWL-'."
        echo -e "       The phone app only finds OWL-* hotspots.${NC}"
    fi

    # 2. CM camera overlay — a shipped CM5 without it never finds its camera
    # (autodetect silently no-ops on Compute Modules), so a conflict or write
    # failure is a ship blocker. exit 2 just means a reboot is needed, which
    # arming requires anyway.
    configure_camera
    if [[ $? -eq 1 ]]; then
        echo -e "${CROSS} Camera boot config failed. Nothing was armed."
        exit 1
    fi

    # 3. Put the hotspot on this unit's own setup password, BEFORE the flag
    # is touched, so an aborted arm never leaves a unit that boots into setup
    # mode with a password nobody has.
    if ! ensure_setup_password; then
        echo -e "${CROSS} No setup password for this unit. Nothing was armed."
        exit 1
    fi
    if ! nmcli con modify "$HOTSPOT" wifi-sec.psk "${SETUP_PSK}"; then
        echo -e "${CROSS} Could not reset the hotspot password. Nothing was armed."
        exit 1
    fi
    echo -e "${TICK} Hotspot '${HOTSPOT}' is on this unit's own setup password"
    show_setup_card "$HOTSPOT"

    # 3b. Colliding install-default SSID (OWL-1, OWL-2, ...): rename to the
    # serial-derived name before shipping. Two units broadcasting the same
    # SSID cannot be told apart by the phone. Arm-time only — deployed
    # units are never renamed silently (farmers' phones look for the
    # stored name); custom SSIDs are left alone.
    CURRENT_SSID=$(nmcli -t -f 802-11-wireless.ssid con show "$HOTSPOT" 2>/dev/null | cut -d: -f2)
    if [[ "$CURRENT_SSID" =~ ^OWL-[0-9]+$ ]]; then
        NEW_SSID=$(serial_ssid || true)
        if [[ -n "$NEW_SSID" && "$NEW_SSID" != "$CURRENT_SSID" ]]; then
            if nmcli con modify "$HOTSPOT" 802-11-wireless.ssid "$NEW_SSID"; then
                echo -e "${TICK} Hotspot SSID '${CURRENT_SSID}' is an install default: renamed to '${NEW_SSID}'"
            else
                echo -e "${ORANGE}[WARN] Could not rename colliding SSID '${CURRENT_SSID}'; shipping as-is.${NC}"
            fi
        fi
    fi

    # 4. systemd units — heredocs with expanded variables, same pattern as
    # owl_setup.sh and controller/shared/setup.sh (a template+sed step here
    # once shipped a doubled python path).
    # OnFailure: if setup_app.py cannot start (broken venv, bad path), the
    # fallback unit serves the journal tail on the same port so the phone
    # app shows the real error instead of "Failed to fetch".
    if ! cat > "${UNIT_DEST}" <<EOF
[Unit]
Description=OWL First-Boot Setup Service
ConditionPathExists=${FLAG_PATH}
After=NetworkManager.service network-online.target
Wants=network-online.target
OnFailure=owl-firstboot-fallback.service
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
# Root: nmcli hotspot control, ufw, avahi service file, flag removal
User=root
WorkingDirectory=${OWL_DIR}/controller/setup
ExecStart=${VENV_BIN}/python ${OWL_DIR}/controller/setup/setup_app.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    then
        echo -e "${CROSS} Could not install the systemd unit. Nothing was armed."
        exit 1
    fi

    # System python on purpose: the venv is one of the things that may be
    # broken when this unit fires. Started only via OnFailure, never enabled.
    if ! cat > "${FALLBACK_UNIT_DEST}" <<EOF
[Unit]
Description=OWL First-Boot Setup Fallback (error responder on :${SETUP_PORT})
ConditionPathExists=${FLAG_PATH}

[Service]
Type=simple
User=root
ExecStart=/usr/bin/python3 ${OWL_DIR}/controller/setup/fallback_server.py
Restart=on-failure
RestartSec=5
EOF
    then
        echo -e "${CROSS} Could not install the fallback unit. Nothing was armed."
        exit 1
    fi

    systemctl daemon-reload
    if ! systemctl enable owl-firstboot.service; then
        echo -e "${CROSS} Could not enable owl-firstboot.service. Nothing was armed."
        exit 1
    fi
    echo -e "${TICK} owl-firstboot.service installed and enabled (+ failure responder)"

    # 5. Firewall: setup API reachable after a WiFi join too.
    # Best-effort from here down to the flag — the service's startup()
    # re-creates the ufw rule and avahi advert itself.
    ufw allow ${SETUP_PORT}/tcp >/dev/null 2>&1 || \
        echo -e "${ORANGE}[WARN] ufw rule not added (startup() re-adds it)${NC}"
    echo -e "${TICK} ufw allows ${SETUP_PORT}/tcp"

    # 6. Avahi: the phone rediscovers the OWL on the home network via this
    cat > "${AVAHI_FILE}" <<EOF
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">OWL Setup on %h</name>
  <service>
    <type>_owl-setup._tcp</type>
    <port>${SETUP_PORT}</port>
  </service>
</service-group>
EOF
    systemctl reload avahi-daemon 2>/dev/null || true
    echo -e "${TICK} avahi advertises _owl-setup._tcp:${SETUP_PORT}"

    # 7. Dashboard re-arm path. Security: sudoers must never point at a
    # user-writable file (the repo belongs to ${CURRENT_USER}), so install
    # a self-contained root-owned helper and allow only that. Touching the
    # flag is a complete re-arm — the service's startup() puts the hotspot
    # back on this unit's own setup password (${SETUP_PSK_FILE}) and
    # re-applies the avahi advert and firewall rule itself.
    cat > "${REARM_HELPER}" <<EOF
#!/bin/sh
# Created by install_firstboot.sh — re-arms OWL first-boot setup mode.
# Deliberately minimal: the owl-firstboot service restores everything
# else it needs at startup. An EMPTY flag is a new setup run (the service
# writes its run id into it), so the previous run's state is never
# resumed. sync: the flag lives on FAT32 and must survive an immediate
# power-off.
: > "${FLAG_PATH}"
sync
EOF
    chown root:root "${REARM_HELPER}"
    chmod 755 "${REARM_HELPER}"

    cat > "${SUDOERS_FILE}" <<EOF
# Allow the OWL dashboard to re-enter first-boot setup mode
${CURRENT_USER} ALL=(root) NOPASSWD: ${REARM_HELPER}
EOF
    chmod 440 "${SUDOERS_FILE}"
    echo -e "${TICK} root-owned re-arm helper (${REARM_HELPER}) + sudoers entry"

    # 7b. Cloud provisioning helper (shared with setup.sh, see install_cloud_helper).
    if ! install_cloud_helper; then
        echo -e "${CROSS} Cloud provisioning helper not installed. Nothing was armed."
        exit 1
    fi

    # 8. State dir + flag — the actual arm, LAST so a failure anywhere above
    # leaves the unit un-armed rather than half-armed.
    mkdir -p /var/lib/owl
    # Empty, not touched: an empty flag is a new setup run (see the helper)
    if ! : > "${FLAG_PATH}"; then
        echo -e "${CROSS} Could not write the flag file (${FLAG_PATH}). Not armed."
        exit 1
    fi
    # /boot/firmware is FAT32: an unsynced flag write silently vanishes on
    # a bench power-cut ("power off and box it") and the unit ships un-armed
    # (2026-08-15 bench: flag confirmed written, gone after power-off).
    sync
    echo -e "${TICK} First-boot flag set (${FLAG_PATH}, synced to disk)"

    echo -e "${GREEN}[DONE] Reboot to enter first-boot setup mode.${NC}"
}

disarm() {
    echo -e "${GREEN}[INFO] Disarming first-boot setup mode...${NC}"
    rm -f "${FLAG_PATH}"
    # The run's state goes with it, or a later arm could pick it up
    rm -f /var/lib/owl/firstboot_state.json
    sync
    systemctl disable owl-firstboot.service 2>/dev/null || true
    systemctl stop owl-firstboot.service 2>/dev/null || true
    systemctl stop owl-firstboot-fallback.service 2>/dev/null || true
    rm -f "${UNIT_DEST}" "${FALLBACK_UNIT_DEST}"
    systemctl daemon-reload
    rm -f "${AVAHI_FILE}"
    systemctl reload avahi-daemon 2>/dev/null || true
    ufw delete allow ${SETUP_PORT}/tcp >/dev/null 2>&1 || true
    rm -f "${SUDOERS_FILE}"
    rm -f "${REARM_HELPER}"
    echo -e "${TICK} First-boot surface removed"
}

case "$MODE" in
    --arm) arm ;;
    --disarm) disarm ;;
    # Standalone entry for owl_setup.sh (and field debugging): only the
    # camera overlay config, propagating its exit code (2 = reboot needed).
    # Deliberately untouched by --disarm — the overlay is hardware truth,
    # not setup surface.
    --camera-config) configure_camera; exit $? ;;
    # owl_setup.sh --factory entry: nRF9151 modem UART + power and the
    # external Wi-Fi antenna (dtparam=ant2) boot config.
    --gps-config) configure_gps_uart; exit $? ;;
    # controller/shared/setup.sh entry (every standalone unit): the phone app
    # can connect a self-installed OWL to Noktura from device settings.
    --cloud-helper) install_cloud_helper; exit $? ;;
    # controller/shared/setup.sh --factory entry: make sure the unit has its
    # own setup password before the hotspot is created. On a self-built OWL,
    # run by a person, it also shows the setup card again.
    --setup-password)
        ensure_setup_password || exit $?
        if [[ -t 1 ]]; then
            show_setup_card "$(find_hotspot_connection || true)"
        fi
        exit 0 ;;
    *) echo -e "${CROSS} Unknown option '$MODE' (use --arm, --disarm, --camera-config, --gps-config, --cloud-helper or --setup-password)"; exit 1 ;;
esac
