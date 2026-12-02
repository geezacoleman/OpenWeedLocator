#!/usr/bin/env bash
# Root-side pieces the OWL needs for model uploads and Set up Hailo (v3.29).
#
#   sudo bash ~/owl/tools/model_support_setup.sh
#
# controller/shared/setup.sh runs this on every OWL. A unit that reached 3.29
# by a software update (which runs as the OWL user, never root) needs it run
# once by hand: until then the dashboards and the app refuse an upload over
# 1 MB (nginx's default) and Set up Hailo, and say why.
#
# What it changes, all safe to re-run:
#   /usr/local/lib/owl/hailo_setup.sh, patch_hailo_dkms.sh
#       Root-owned copies of tools/hailo_setup.sh and tools/patch_hailo_dkms.sh.
#       sudo never runs the repo copies: the OWL user can write those.
#   /etc/sudoers.d/94-owl-hailo
#       The OWL user may run exactly /usr/local/lib/owl/hailo_setup.sh, no
#       arguments (owl_update.sh --with-hailo). Checked with visudo first.
#   /etc/nginx/sites-available/owl-dash
#       client_max_body_size 250m in the HTTPS server (standalone dashboard),
#       so model uploads reach the dashboard. Same limit as the networked
#       controller. Checked with nginx -t, then nginx reloads.
#
# Exit: 0 done, 1 something failed (the lines above say what).

set -u

R="${OWL_SYSTEM_ROOT:-}"                     # tests point this at a scratch directory
OWL_USER="${OWL_USER:-${SUDO_USER:-$(whoami)}}"
REPO_DIR="${OWL_REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
HELPER_DIR="$R/usr/local/lib/owl"
SUDOERS_FILE="$R/etc/sudoers.d/94-owl-hailo"
NGINX_SITE="$R/etc/nginx/sites-available/owl-dash"
UPLOAD_LIMIT="250m"

if [[ $EUID -ne 0 && -z "$R" ]]; then
    echo "[ERROR] run with sudo: sudo bash $0" >&2
    exit 1
fi
if [[ -z "$OWL_USER" || "$OWL_USER" == "root" ]]; then
    echo "[ERROR] run it with sudo from the OWL user's account, not as root" >&2
    exit 1
fi

failed=0

# ---- Set up Hailo: root-owned helper + sudoers --------------------------------
if [[ -f "$REPO_DIR/tools/hailo_setup.sh" && -f "$REPO_DIR/tools/patch_hailo_dkms.sh" ]]; then
    if install -d -m 755 "$HELPER_DIR" \
        && install -m 755 "$REPO_DIR/tools/hailo_setup.sh" "$HELPER_DIR/hailo_setup.sh" \
        && install -m 755 "$REPO_DIR/tools/patch_hailo_dkms.sh" "$HELPER_DIR/patch_hailo_dkms.sh"; then
        if [[ -z "$R" ]]; then
            chown root:root "$HELPER_DIR" "$HELPER_DIR/hailo_setup.sh" "$HELPER_DIR/patch_hailo_dkms.sh"
        fi
        echo "[OK] Hailo set-up helper installed in ${HELPER_DIR#$R}"
    else
        echo "[ERROR] could not install the Hailo set-up helper" >&2
        failed=1
    fi

    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
# Managed by OWL tools/model_support_setup.sh
# Set up Hailo from the dashboard / phone app (owl_update.sh --with-hailo).
# "" = no arguments allowed.
${OWL_USER} ALL=(ALL) NOPASSWD: /usr/local/lib/owl/hailo_setup.sh ""
EOF
    if [[ -n "$R" ]] || visudo -cf "$tmp" >/dev/null; then
        mkdir -p "$(dirname "$SUDOERS_FILE")"
        install -m 440 "$tmp" "$SUDOERS_FILE" && echo "[OK] sudo rule ${SUDOERS_FILE#$R}"
    else
        echo "[ERROR] the generated Hailo sudoers failed visudo - not installed" >&2
        failed=1
    fi
    rm -f "$tmp"
else
    echo "[WARN] tools/hailo_setup.sh not found in $REPO_DIR: Set up Hailo stays unavailable" >&2
fi

# ---- Model uploads through nginx ------------------------------------------------
if [[ -f "$NGINX_SITE" ]]; then
    if grep -qE '^\s*client_max_body_size' "$NGINX_SITE"; then
        echo "[OK] nginx upload limit already set"
    elif grep -q 'listen 443 ssl;' "$NGINX_SITE"; then
        cp "$NGINX_SITE" "$NGINX_SITE.bak"
        # Under the HTTPS server's listen line (standalone and networked OWLs alike)
        sed -i "0,/listen 443 ssl;/s//listen 443 ssl;\n    client_max_body_size ${UPLOAD_LIMIT};/" "$NGINX_SITE"
        if [[ -n "$R" ]] || nginx -t >/dev/null 2>&1; then
            [[ -n "$R" ]] || systemctl reload nginx
            rm -f "$NGINX_SITE.bak"
            echo "[OK] nginx accepts uploads up to ${UPLOAD_LIMIT}"
        else
            mv "$NGINX_SITE.bak" "$NGINX_SITE"
            echo "[ERROR] nginx rejected the new upload limit; the old config is back" >&2
            failed=1
        fi
    else
        echo "[WARN] ${NGINX_SITE#$R} has no HTTPS server: upload limit not changed" >&2
    fi
else
    echo "[WARN] ${NGINX_SITE#$R} not found (not set up with controller/shared/setup.sh?)" >&2
fi

exit "$failed"
