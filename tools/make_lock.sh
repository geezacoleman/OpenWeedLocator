#!/bin/bash
# =============================================================================
# make_lock.sh - write the release lock files on the reference unit
# =============================================================================
#
# requirements.txt says what the OWL needs. A lock file says exactly which
# versions the reference unit ended up with. owl_setup.sh and owl_update.sh
# give the lock to pip as constraints, so every unit installed from the
# release gets those versions, and CI checks them for known vulnerabilities
# (tools/lock_audit.py).
#
# WHAT GOES IN A LOCK
#   The packages pip installed into the owl virtualenv (pip freeze --local).
#   The virtualenv also sees the system Python packages (it is made with
#   --system-site-packages: picamera2, the system NumPy, the Hailo runtime).
#   Those come from apt, so they belong in the Debian package list of the
#   release and are left out here. pip could not install them anyway.
#
# USAGE (on the reference unit, as the owl user, from a fresh install)
#   bash tools/make_lock.sh          write requirements.lock. The unit must
#                                    not have AI installed yet
#   bash tools/make_lock.sh --ai     write requirements-gog.lock: what
#                                    installing AI added. Run after the line
#                                    above, once AI is installed
#   bash tools/make_lock.sh --check  compare this unit with the lock files.
#                                    Exit 1 on any difference. A fresh install
#                                    of the release must pass
#   bash tools/make_lock.sh --clear  empty both lock files, so the next
#                                    reference install takes new versions
#
#   OWL_VENV=/path/to/venv replaces ~/.virtualenvs/owl.
# =============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${OWL_VENV:-$HOME/.virtualenvs/owl}"
CORE_LOCK="$REPO_DIR/requirements.lock"
AI_LOCK="$REPO_DIR/requirements-gog.lock"
# One locked version. owl_setup.sh, owl_update.sh and tools/lock_audit.py
# look for the same thing.
PIN_RE='^[A-Za-z0-9][A-Za-z0-9._-]*=='

fail() {
    echo "[ERROR] $*" >&2
    exit 1
}

# The locked versions in a lock file, sorted. Nothing for an empty or missing file.
lock_pins() {
    if [[ -f "$1" ]]; then
        tr -d '\r' <"$1" | grep -E "$PIN_RE" | LC_ALL=C sort || true
    fi
}

# What pip installed into the virtualenv, sorted.
venv_pins() {
    [[ -x "$VENV/bin/pip" ]] || fail "no virtualenv at $VENV (set OWL_VENV if it is somewhere else)"
    local frozen odd
    frozen="$("$VENV/bin/pip" freeze --local --disable-pip-version-check | tr -d '\r')" \
        || fail "pip freeze failed in $VENV"
    [[ -n "$frozen" ]] || fail "pip has installed nothing into $VENV"
    # An editable or URL install has no version to lock, and a release is not
    # built from one.
    odd="$(grep -Ev "$PIN_RE" <<<"$frozen" || true)"
    if [[ -n "$odd" ]]; then
        fail "these are not plain released packages. Remove them from the virtualenv and run this again:"$'\n'"$odd"
    fi
    LC_ALL=C sort <<<"$frozen"
}

has_ai() {
    grep -Eqi '^(torch|ultralytics)==' <<<"$1"
}

# <lock file> <requirements file> <command that fills it> [versions]
write_lock() {
    local file="$1" requirements="$2" command="$3" pins="${4:-}"
    {
        echo "# Exact versions for $requirements, taken from the reference unit."
        echo "# Written by: $command. Do not edit by hand."
        echo "#"
        echo "# pip reads this as a constraints file: owl_setup.sh and owl_update.sh pass it"
        echo "# with -c, so $requirements still says what is needed and this file says"
        echo "# which version. CI checks every line for known vulnerabilities"
        echo "# (tools/lock_audit.py). Packages from apt (picamera2, the system NumPy, the"
        echo "# Hailo runtime) are not listed: they are in the Debian package list."
        echo "#"
        if [[ -n "$pins" ]]; then
            echo "# $(reference_unit)"
            echo "$pins"
        else
            echo "# No versions yet. Until this file is filled, installs and updates use"
            echo "# $requirements alone, as before 3.30."
        fi
    } >"$file"
}

reference_unit() {
    local owl python os
    owl="$(cd "$REPO_DIR" && "$VENV/bin/python" -c 'import version; print(version.VERSION)' 2>/dev/null | tr -d '\r' || true)"
    python="$("$VENV/bin/python" -c 'import platform; print(platform.python_version())' 2>/dev/null | tr -d '\r' || true)"
    os="$(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-}" || true)"
    echo "Reference unit: OWL ${owl:-unknown}, Python ${python:-unknown}, ${os:-unknown OS}, $(uname -m), $(date +%Y-%m-%d)"
}

make_core() {
    local frozen
    frozen="$(venv_pins)"
    if has_ai "$frozen"; then
        fail "AI is installed in this virtualenv. requirements.lock comes from a unit without AI. Make it there first, then install AI and run: bash tools/make_lock.sh --ai"
    fi
    write_lock "$CORE_LOCK" requirements.txt "bash tools/make_lock.sh" "$frozen"
    echo "[OK] requirements.lock: $(wc -l <<<"$frozen" | tr -d ' ') versions"
    if grep -qi '^numpy==' <<<"$frozen"; then
        echo "[WARN] numpy is in the virtualenv, so the lock pins it. picamera2 is built against the system NumPy: check the two versions match"
    fi
    # The AI lock is the difference from this file, so an old one no longer fits
    write_lock "$AI_LOCK" requirements-gog.txt "bash tools/make_lock.sh --ai"
    echo "[INFO] requirements-gog.lock emptied. To fill it: install AI on this unit, then run bash tools/make_lock.sh --ai"
}

make_ai() {
    local core frozen moved added
    core="$(lock_pins "$CORE_LOCK")"
    [[ -n "$core" ]] || fail "requirements.lock has no versions yet. Run bash tools/make_lock.sh first, before AI is installed"
    frozen="$(venv_pins)"
    has_ai "$frozen" || fail "AI is not installed in this virtualenv. Install it first (Install AI in the app, or bash owl_update.sh --with-ai)"
    # Everything requirements.lock pins must still be here at that version
    moved="$(LC_ALL=C comm -23 <(echo "$core") <(echo "$frozen"))"
    if [[ -n "$moved" ]]; then
        fail "this unit no longer matches requirements.lock (installing AI changed these, or the lock is from another unit):"$'\n'"$moved"
    fi
    added="$(LC_ALL=C comm -13 <(echo "$core") <(echo "$frozen"))"
    write_lock "$AI_LOCK" requirements-gog.txt "bash tools/make_lock.sh --ai" "$added"
    echo "[OK] requirements-gog.lock: $(wc -l <<<"$added" | tr -d ' ') versions"
}

check() {
    local expected frozen missing extra
    expected="$(lock_pins "$CORE_LOCK")"
    [[ -n "$expected" ]] || fail "requirements.lock has no versions yet: nothing to compare with"
    frozen="$(venv_pins)"
    if has_ai "$frozen"; then
        [[ -n "$(lock_pins "$AI_LOCK")" ]] || fail "AI is installed but requirements-gog.lock has no versions yet"
        expected="$(printf '%s\n%s\n' "$expected" "$(lock_pins "$AI_LOCK")" | LC_ALL=C sort)"
    fi
    missing="$(LC_ALL=C comm -23 <(echo "$expected") <(echo "$frozen"))"
    extra="$(LC_ALL=C comm -13 <(echo "$expected") <(echo "$frozen"))"
    if [[ -z "$missing" && -z "$extra" ]]; then
        echo "[OK] this unit matches the lock: $(wc -l <<<"$frozen" | tr -d ' ') packages"
        return 0
    fi
    if [[ -n "$missing" ]]; then
        echo "[ERROR] in the lock, not on this unit at that version:"
        echo "$missing"
    fi
    if [[ -n "$extra" ]]; then
        echo "[ERROR] on this unit, not in the lock at that version:"
        echo "$extra"
    fi
    return 1
}

case "${1:-}" in
    "")       make_core ;;
    --ai)     make_ai ;;
    --check)  check ;;
    --clear)
        write_lock "$CORE_LOCK" requirements.txt "bash tools/make_lock.sh"
        write_lock "$AI_LOCK" requirements-gog.txt "bash tools/make_lock.sh --ai"
        echo "[OK] both lock files emptied"
        ;;
    *)
        echo "Usage: bash tools/make_lock.sh [--ai | --check | --clear]" >&2
        exit 2
        ;;
esac
