#!/bin/bash
# =============================================================================
# owl_update.sh — OWL software updater (manual + unattended)
# =============================================================================
#
# Updates the OWL repo to a named git ref (branch or tag) while preserving
# per-unit field configuration, then reinstalls Python dependencies and
# restarts the service. On ANY failure after changes begin, automatically

# rolls back to the pre-update state.
#
# USAGE
#   Manual (SSH):      bash owl_update.sh [--ref main]
#   Unattended (MQTT): launched via systemd-run by utils/mqtt_manager.py:
#                      owl_update.sh --unattended --ref main \
#                          --request-id <uuid> --status-file <path>
#
# OPTIONS
#   --ref REF          Branch or tag to update to (default: current branch).
#                      'latest' = the newest vX.Y.Z release tag (the app's
#                      default, so untagged branch commits never reach a unit)
#   --profile P        owl | controller (default: auto-detect)
#   --unattended       No prompts; failures roll back automatically
#   --request-id ID    Correlation id echoed into the status file
#   --status-file F    JSON status file path (default: <repo>/.update_status.json)
#   --no-restart       Skip the service restart + health check
#   --with-ai          Also install AI (requirements-gog.txt: CPU-only torch,
#                      ultralytics, ncnn) into the same venv. OWL profile only.
#                      Inside the same rollback handling as everything else.
#   --with-hailo       Set up the Hailo AI accelerator too (implies --with-ai):
#                      runs the root-owned /usr/local/lib/owl/hailo_setup.sh
#                      that tools/model_support_setup.sh installs, then reboots
#                      once the update is complete so the driver loads.
#   --yes              Manual mode: don't prompt before restarting the service
#   --allow-downgrade  Manual runs only: install a release older than the
#                      one installed. A factory unit refuses that from the
#                      app, the dashboard, Noktura and the rig controller.
#   --recover          Roll back a run that was cut off (power cut, reboot,
#                      kill): reads .update_journal.json, restores the
#                      pre-update commit, field config and stash. Launched
#                      by tools/update_guard.py at the next start.
#
# RELEASE CHECK (3.30)
#   After the fetch and before anything changes, tools/verify_release.sh
#   checks the target: a factory unit installs only a tag signed with the
#   release key in /etc/owl-release/allowed_signers, and no release older
#   than its own. A self-built unit checks and only warns. Refused = status
#   'error', no rollback point, repository and services untouched.
#
# STATUS FILE
#   Written atomically before each phase; consumed by OWLMQTTPublisher and
#   published to the MQTT state topic. Terminal statuses: complete,
#   rolled_back, error (and 'interrupted', set by readers for a status from
#   another boot). Every write carries this boot's id.
#
# JOURNAL
#   .update_journal.json (fsync'd) from the moment a rollback point exists
#   until the run ends. If it is still there at the next start, the run was
#   cut off and --recover rolls it back.
#
# ON-DEVICE VERIFICATION CHECKLIST (cannot be tested off-device)
#   1. Manual run: same-branch, named-branch, tag, bogus ref
#   2. MQTT run: publish update_software, watch state.software_update through
#      the restart; confirm new git_commit in heartbeat
#   3. Rollback: branch with broken requirements.txt (pip fail); branch whose
#      owl.py exits at startup (crash-loop) — both must end 'rolled_back'
#      with field config intact
#   4. Conflict policy: locally modified GENERAL_CONFIG.ini survives update
#   5. Concurrency: second update while one runs is refused
#   6. kill -9 mid-run: next run must not be blocked by a stale lock
# =============================================================================

# --- Self-copy + re-exec -----------------------------------------------------
# git checkout rewrites this file mid-run; bash reads scripts incrementally,
# so the running copy must live outside the repo.
if [[ "${1:-}" != "--copied" ]]; then
    _SELF="$(realpath "${BASH_SOURCE[0]}")"
    _RUNCOPY="$(mktemp "${XDG_RUNTIME_DIR:-/tmp}/owl_update.XXXXXX.sh")"
    cp "$_SELF" "$_RUNCOPY"
    chmod +x "$_RUNCOPY"
    exec bash "$_RUNCOPY" --copied "$_SELF" "$@"
fi

set -Eeuo pipefail

ORIGINAL_SCRIPT="$2"
shift 2
RUNCOPY="$(realpath "${BASH_SOURCE[0]}")"
REPO_DIR="$(dirname "$ORIGINAL_SCRIPT")"

# --- Globals ------------------------------------------------------------------
TS="$(date +%Y%m%d_%H%M%S)"
REF=""
PROFILE=""
UNATTENDED=0
REQUEST_ID=""
STATUS_FILE="$REPO_DIR/.update_status.json"
JOURNAL_FILE="$REPO_DIR/.update_journal.json"
NO_RESTART=0
ASSUME_YES=0
WITH_AI=0
WITH_HAILO=0
# Root-owned copy of tools/hailo_setup.sh (sudoers never runs a file the OWL
# user can write). Installed by controller/shared/setup.sh.
HAILO_HELPER=/usr/local/lib/owl/hailo_setup.sh
RECOVER=0
ALLOW_DOWNGRADE=0

SERVICE=""
DASH_SERVICE=""           # owl-dash.service on an OWL that has the dashboard
VENV=""
REQUIREMENTS=""
PIP_TMP=""                # set only once the lock is held (see cleanup)

STARTED_AT="$(date +%s)"
FROM_DESC=""
TO_DESC=""

# Rollback bookkeeping
ROLLBACK_READY=0          # rollback point recorded (tag + config backup)
CHANGES_MADE=0            # repo has been mutated (checkout or beyond)
ROLLBACK_COMMIT=""
ROLLBACK_BRANCH=""        # empty => was detached
BACKUP_DIR=""
STASHED=0
STASH_SHA=""              # the field-modification stash, until it is popped
IN_ROLLBACK=0

LOG_DIR="$REPO_DIR/logs/updates"
LOG_FILE="$LOG_DIR/owl_update_${TS}.log"

cleanup() {
    # Safe on Linux: bash holds an open fd to the copy, unlink doesn't affect it.
    rm -f "$RUNCOPY"
    # Empty for a run refused by the lock, so it never deletes the live run's dir.
    if [[ -n "$PIP_TMP" ]]; then rm -rf "$PIP_TMP"; fi
}
trap cleanup EXIT

# --- pip ------------------------------------------------------------------------
# TMPDIR on disk: Trixie mounts /tmp as tmpfs (half of RAM, 1 GB on a 2 GB
# CM5) and pip unpacks wheels there. No cache: ~/.cache/pip would hold a
# second copy of every wheel on a 16 GB eMMC.
pip_install() {
    TMPDIR="$PIP_TMP" "$VENV/bin/pip" install --no-input --no-cache-dir "$@"
}

# Exact versions from the reference unit (tools/make_lock.sh), given to pip as
# constraints. A ref with no lock, or a lock with no versions in it yet,
# installs as before. A locked install that fails (a version with no build for
# this unit's Python, say) is repeated without the lock: a lock must never be
# the reason an update fails.
pip_install_locked() {
    local lock="$1"
    shift
    if grep -Eq '^[A-Za-z0-9][A-Za-z0-9._-]*==' "$lock" 2>/dev/null; then
        log "Using the exact versions in $(basename "$lock")"
        if pip_install -c "$lock" "$@"; then return 0; fi
        log "WARNING: install with the locked versions failed. Installing without the lock: versions may differ from the release"
    fi
    pip_install "$@"
}

install_ai_deps() {
    # Hold numpy and OpenCV where they are. ultralytics wants opencv-python,
    # which pip doesn't know opencv-contrib-python already provides, so it
    # would put the newest OpenCV over cv2 and could move numpy under
    # picamera2. Same version = the same cv2 (OWL uses no contrib modules).
    local constraints="$PIP_TMP/ai-constraints.txt" v
    : >"$constraints"
    v="$("$VENV/bin/python" -c 'import numpy; print(numpy.__version__)' 2>/dev/null || true)"
    if [[ -n "$v" ]]; then echo "numpy==$v" >>"$constraints"; fi
    v="$("$VENV/bin/pip" show opencv-contrib-python 2>/dev/null | sed -n 's/^Version: //p' || true)"
    if [[ -n "$v" ]]; then echo "opencv-python==$v" >>"$constraints"; fi

    # The AI lock covers the rest. Its own numpy and OpenCV lines are left
    # out: on this unit the two holds above decide those, and two different
    # versions for one package would fail the install.
    local lock="$PIP_TMP/requirements-gog.lock"
    grep -Eiv '^(numpy|opencv-python)==' "$REPO_DIR/requirements-gog.lock" >"$lock" 2>/dev/null || true

    # requirements-gog.txt pins torch +cpu; the check catches a ref that doesn't.
    pip_install_locked "$lock" -c "$constraints" -r "$REPO_DIR/requirements-gog.txt"
    "$VENV/bin/python" -c 'import torch, ultralytics, cv2; assert torch.version.cuda is None, "CUDA torch installed"; print("AI ready: torch", torch.__version__, "ultralytics", ultralytics.__version__, "OpenCV", cv2.__version__)'
}

# --- Security event log ---------------------------------------------------------
# One line per finished run (utils/security_log.py). Never fatal, and silent
# on a tree from before 3.30 that has no such file.
security_event() {
    local outcome=failed
    if [[ "$1" == "complete" ]]; then outcome=ok; fi
    /usr/bin/python3 -I "$REPO_DIR/utils/security_log.py" update_result "$outcome" \
        "result=$1" "ref=$REF" "from=$FROM_DESC" "to=$TO_DESC" "reason=${2:-}" >/dev/null 2>&1 || true
}

# --- Status file --------------------------------------------------------------
write_status() {
    local status="$1" error="${2:-}" rollback_failed="${3:-false}" code="${4:-}"
    case "$status" in
        complete|rolled_back|error) security_event "$status" "$error" ;;
    esac
    # Built with system python3: the venv may be mid-reinstall, and python
    # handles JSON escaping of arbitrary error strings.
    /usr/bin/python3 - "$STATUS_FILE" <<'PYEOF' "$status" "$error" "$rollback_failed" "$REQUEST_ID" "$REF" "$FROM_DESC" "$TO_DESC" "$STARTED_AT" "$LOG_FILE" "$code"
import json, os, sys, time
path = sys.argv[1]
status, error, rollback_failed, request_id, ref, from_d, to_d, started, log, code = sys.argv[2:12]
payload = {
    "request_id": request_id,
    "status": status,
    "ref": ref,
    "from": from_d,
    "to": to_d,
    "error": error,
    "code": code,
    "rollback_failed": rollback_failed == "true",
    "started_at": int(started),
    "updated_at": int(time.time()),
    "pid": os.getppid(),
    "log_file": log,
}
try:
    with open("/proc/sys/kernel/random/boot_id") as f:
        payload["boot_id"] = f.read().strip()
except OSError:
    pass
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(payload, f)
os.replace(tmp, path)
PYEOF
}

log() { echo "[$(date '+%H:%M:%S')] $*"; }

# --- Journal (what --recover needs to undo a run that was cut off) -----------
write_journal() {
    /usr/bin/python3 - "$JOURNAL_FILE" <<'PYEOF' "$ROLLBACK_COMMIT" "$ROLLBACK_BRANCH" "$BACKUP_DIR" "$STASH_SHA" "$REQUEST_ID" "$REF" "$PROFILE" "$TS"
import json, os, sys
path = sys.argv[1]
commit, branch, backup, stash, request_id, ref, profile, ts = sys.argv[2:10]
try:
    with open("/proc/sys/kernel/random/boot_id") as f:
        boot_id = f.read().strip()
except OSError:
    boot_id = ""
payload = {"rollback_commit": commit, "rollback_branch": branch, "backup_dir": backup,
           "stash_sha": stash, "request_id": request_id, "ref": ref, "profile": profile,
           "ts": ts, "boot_id": boot_id, "attempts": 0}
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(payload, f)
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp, path)
fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PYEOF
}

clear_journal() {
    rm -f "$JOURNAL_FILE"
    sync 2>/dev/null || true
}

fail_terminal() {
    # Terminal error before any repo changes — no rollback needed. A code,
    # where there is one, is what other software goes by; the text is for people.
    local msg="$1" code="${2:-}"
    log "ERROR: $msg"
    write_status error "$msg" false "$code"
    exit 1
}

# --- Release check (3.30) -------------------------------------------------------
# Before the rollback point: a refused release leaves nothing behind.
verify_release() {
    local ref_type="$1" installed="$2" checker="$REPO_DIR/tools/verify_release.sh"
    local out rc=0 extra=()
    if [[ "$ALLOW_DOWNGRADE" == "1" ]]; then extra+=(--allow-downgrade); fi
    out="$(bash "$checker" --ref "$REF" --type "$ref_type" --installed "$installed" ${extra[@]+"${extra[@]}"} 2>&1)" || rc=$?
    if [[ -n "$out" ]]; then log "$out"; fi
    case "$rc" in
        0)  ;;
        10) fail_terminal "Release not signed by Noktura" release_not_signed ;;
        11) fail_terminal "Release older than installed ($installed)" release_older ;;
        *)  fail_terminal "Release check failed" release_check_failed ;;
    esac
}

# --- Failure handling / rollback ----------------------------------------------
on_failure() {
    local line="$1" cmd="$2"
    trap - ERR
    set +e
    if [[ "$IN_ROLLBACK" == "1" ]]; then
        log "ERROR during rollback at line $line: $cmd"
        write_status error "rollback failed at: $cmd" true
        exit 1
    fi
    local original_error="failed at line $line: $cmd"
    log "ERROR: $original_error"
    if [[ "$CHANGES_MADE" == "1" && "$ROLLBACK_READY" == "1" ]]; then
        rollback "$original_error"
    else
        # Nothing checked out yet. A stash made before this point is put back.
        if [[ -n "$STASH_SHA" ]]; then
            git stash pop >/dev/null 2>&1 || log "WARNING: field modifications are kept in git stash ($STASH_SHA)"
        fi
        clear_journal
        write_status error "$original_error"
        exit 1
    fi
}
trap 'on_failure "${BASH_LINENO[0]}" "$BASH_COMMAND"' ERR

on_terminated() {
    # systemd stops the unit at RuntimeMaxSec (an AI install over a slow
    # link can get there). Every process in the unit gets SIGTERM, tee
    # included, so log straight to the file from here on, then roll back.
    exec >>"$LOG_FILE" 2>&1
    on_failure "$LINENO" "stopped by systemd: the update ran past its time limit"
}
trap on_terminated TERM

rollback() {
    local original_error="$1"
    IN_ROLLBACK=1
    log "Rolling back to ${ROLLBACK_COMMIT:0:7}..."
    write_status rolling_back "$original_error"

    cd "$REPO_DIR"
    # Abort any half-finished stash merge state, then restore the tree.
    git merge --abort >/dev/null 2>&1 || true
    git reset --merge >/dev/null 2>&1 || true
    if [[ -n "$ROLLBACK_BRANCH" ]]; then
        git checkout -f "$ROLLBACK_BRANCH" || { write_status error "rollback: checkout $ROLLBACK_BRANCH failed (original: $original_error)" true; exit 1; }
        git reset --hard "$ROLLBACK_COMMIT" || { write_status error "rollback: reset failed (original: $original_error)" true; exit 1; }
    else
        git checkout -f --detach "$ROLLBACK_COMMIT" || { write_status error "rollback: detached checkout failed (original: $original_error)" true; exit 1; }
    fi
    # NO git clean — untracked field files (CONTROLLER.ini, models, creds) stay.

    # Field modifications stashed before the checkout and never popped: put
    # them back. The stash was made on ROLLBACK_COMMIT, so it applies cleanly.
    if [[ -n "$STASH_SHA" ]] && git stash list --format=%H | grep -qx "$STASH_SHA"; then
        log "Re-applying the field modifications stashed before the update..."
        if git stash apply "$STASH_SHA" >/dev/null 2>&1; then
            local ref_name
            ref_name="$(git stash list --format='%gd %H' | awk -v sha="$STASH_SHA" '$2 == sha { print $1 }' | head -n 1)"
            if [[ -n "$ref_name" ]]; then git stash drop "$ref_name" >/dev/null 2>&1 || true; fi
            git restore --staged -- . >/dev/null 2>&1 || true
        else
            log "WARNING: stash re-apply failed; it is kept in git stash ($STASH_SHA)"
        fi
    fi

    # Field config restore: the backup, not the stash, is authoritative.
    if [[ -n "$BACKUP_DIR" && -d "$BACKUP_DIR" ]]; then
        cp -a "$BACKUP_DIR/." "$REPO_DIR/config/" || { write_status error "rollback: config restore failed (original: $original_error)" true; exit 1; }
    fi

    # Best-effort dependency restore from the rolled-back tree.
    pip_install_locked "$REPO_DIR/${REQUIREMENTS%.txt}.lock" -r "$REPO_DIR/$REQUIREMENTS" >/dev/null 2>&1 || log "WARNING: pip restore failed (continuing)"

    if [[ "$NO_RESTART" != "1" ]]; then
        if [[ -n "$DASH_SERVICE" ]]; then
            # Best effort: the OWL itself is what the rollback must get back
            sudo -n systemctl restart "$DASH_SERVICE" || log "WARNING: $DASH_SERVICE restart failed"
        fi
        # A crash loop on the broken code can hit systemd's start limit, and
        # then the restart is refused: clear it first
        sudo -n systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
        sudo -n systemctl restart "$SERVICE" || { write_status error "rollback: service restart failed (original: $original_error)" true; exit 1; }
        local i
        for i in $(seq 1 10); do
            sleep 3
            if systemctl is-active --quiet "$SERVICE"; then break; fi
        done
        if ! systemctl is-active --quiet "$SERVICE"; then
            write_status error "rollback: service not active after restart (original: $original_error)" true
            exit 1
        fi
    fi

    log "Rollback complete."
    clear_journal
    write_status rolled_back "$original_error"
    exit 1
}

# --- Recovery of a run that was cut off -----------------------------------------
recover() {
    if [[ ! -f "$JOURNAL_FILE" ]]; then
        log "Nothing to recover (no journal)."
        exit 0
    fi
    local fields
    fields="$(/usr/bin/python3 - "$JOURNAL_FILE" <<'PYEOF'
import json, sys
path = sys.argv[1]
with open(path) as f:
    j = json.load(f)
j["attempts"] = int(j.get("attempts", 0) or 0) + 1
with open(path, "w") as f:
    json.dump(j, f)
for key in ("rollback_commit", "rollback_branch", "backup_dir", "stash_sha",
            "request_id", "ref", "attempts"):
    print(str(j.get(key, "") or ""))
PYEOF
)" || { log "ERROR: journal unreadable; removing it"; clear_journal; exit 1; }
    local parts=()
    mapfile -t parts <<<"$fields"
    ROLLBACK_COMMIT="${parts[0]:-}"
    ROLLBACK_BRANCH="${parts[1]:-}"
    BACKUP_DIR="${parts[2]:-}"
    STASH_SHA="${parts[3]:-}"
    REQUEST_ID="${parts[4]:-}"
    REF="${parts[5]:-}"
    if ! [[ "$ROLLBACK_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
        log "ERROR: journal has no valid rollback commit; removing it"
        clear_journal
        exit 1
    fi
    if [[ -n "$ROLLBACK_BRANCH" ]] && { ! [[ "$ROLLBACK_BRANCH" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$ ]] || [[ "$ROLLBACK_BRANCH" == *..* ]]; }; then
        ROLLBACK_BRANCH=""
    fi
    if [[ -n "$BACKUP_DIR" && "$BACKUP_DIR" != "$REPO_DIR/.update_backup/"* ]]; then
        BACKUP_DIR=""
    fi
    if [[ -n "$STASH_SHA" ]] && ! [[ "$STASH_SHA" =~ ^[0-9a-f]{40}$ ]]; then
        STASH_SHA=""
    fi
    log "Recovering an update that was cut off (attempt ${parts[6]:-1}): back to ${ROLLBACK_COMMIT:0:7}"
    ROLLBACK_READY=1
    CHANGES_MADE=1
    rollback "interrupted update (rolled back at the next start)"
}


# --- Argument parsing -----------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ref)          REF="$2"; shift 2 ;;
        --profile)      PROFILE="$2"; shift 2 ;;
        --unattended)   UNATTENDED=1; shift ;;
        --request-id)   REQUEST_ID="$2"; shift 2 ;;
        --status-file)  STATUS_FILE="$2"; shift 2 ;;
        --no-restart)   NO_RESTART=1; shift ;;
        --yes)          ASSUME_YES=1; shift ;;
        --with-ai)      WITH_AI=1; shift ;;
        --with-hailo)   WITH_HAILO=1; WITH_AI=1; shift ;;
        --recover)      RECOVER=1; shift ;;
        --allow-downgrade) ALLOW_DOWNGRADE=1; shift ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
done

main() {
    mkdir -p "$LOG_DIR"
    # Process substitution, not a pipeline — pipefail + tee would trip ERR.
    exec > >(tee -a "$LOG_FILE") 2>&1

    cd "$REPO_DIR"
    log "OWL updater starting (repo: $REPO_DIR, log: $LOG_FILE)"

    # --- Lock (held until process exit; survives the service restart) ---------
    exec 9>"$REPO_DIR/.update_lock"
    if ! flock -n 9; then
        # Not ours to report: the running update owns the status file
        log "ERROR: another update is already in progress"
        exit 1
    fi
    if [[ "$RECOVER" != "1" ]]; then
        write_status starting
    fi

    # --- Profile detection -----------------------------------------------------
    if [[ -z "$PROFILE" ]]; then
        if systemctl cat owl-controller.service >/dev/null 2>&1 \
           && systemctl cat owl-controller.service | grep -q "$REPO_DIR"; then
            PROFILE="controller"
        elif systemctl cat owl.service >/dev/null 2>&1; then
            PROFILE="owl"
        else
            fail_terminal "cannot auto-detect profile (no owl.service or owl-controller.service) — pass --profile owl|controller"
        fi
    fi
    local user_home
    user_home="$(getent passwd "$(id -un)" | cut -d: -f6)"
    case "$PROFILE" in
        owl)
            SERVICE="owl.service"
            VENV="${OWL_VENV:-$user_home/.virtualenvs/owl}"
            REQUIREMENTS="requirements.txt"
            ;;
        controller)
            SERVICE="owl-controller.service"
            VENV="${OWL_VENV:-$user_home/controller_venv}"
            REQUIREMENTS="requirements-controller.txt"
            ;;
        *) fail_terminal "invalid profile: $PROFILE" ;;
    esac
    if [[ "$WITH_AI" == "1" && "$PROFILE" != "owl" ]]; then
        fail_terminal "--with-ai installs AI on an OWL, not on the $PROFILE"
    fi
    # An older release goes on by hand, by someone logged in to the unit
    if [[ "$ALLOW_DOWNGRADE" == "1" && "$UNATTENDED" == "1" ]]; then
        fail_terminal "--allow-downgrade is for a manual run over SSH"
    fi
    if [[ "$WITH_HAILO" == "1" && "$NO_RESTART" == "1" ]]; then
        fail_terminal "--with-hailo needs a reboot at the end, so it cannot run with --no-restart"
    fi
    # Checked before anything changes: an update cannot install the root helper
    if [[ "$WITH_HAILO" == "1" ]] && { [[ ! -x "$HAILO_HELPER" ]] || ! sudo -n -l "$HAILO_HELPER" >/dev/null 2>&1; }; then
        fail_terminal "Set up Hailo needs a one-time step on this OWL first. Over SSH, run: sudo bash ~/owl/tools/model_support_setup.sh"
    fi
    log "Profile: $PROFILE (service=$SERVICE, venv=$VENV, deps=$REQUIREMENTS)"
    # Fixed name, so a kill -9 leftover is cleared by the next run.
    PIP_TMP="$user_home/.cache/owl-pip-tmp"
    rm -rf "$PIP_TMP"
    mkdir -p "$PIP_TMP"

    if [[ "$RECOVER" == "1" ]]; then
        if [[ "$PROFILE" == "owl" ]] && systemctl cat owl-dash.service >/dev/null 2>&1; then
            DASH_SERVICE="owl-dash.service"
        fi
        recover
    fi
    if [[ -f "$JOURNAL_FILE" ]]; then
        fail_terminal "an earlier update was cut off and has not been rolled back yet (run owl_update.sh --recover)"
    fi

    # --- Preflight ---------------------------------------------------------------
    write_status preflight
    git rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail_terminal "$REPO_DIR is not a git work tree"

    if [[ -z "$REF" ]]; then
        REF="$(git symbolic-ref -q --short HEAD || true)"
        [[ -n "$REF" ]] || fail_terminal "HEAD is detached and no --ref given"
    fi
    if ! [[ "$REF" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$ ]] || [[ "$REF" == *..* ]]; then
        fail_terminal "invalid ref: $REF"
    fi

    [[ -x "$VENV/bin/pip" ]] || fail_terminal "venv pip not found at $VENV/bin/pip"

    # AI peaks at roughly 1.3 GB (estimate, measure on the bench): ~0.3 GB
    # of wheels in PIP_TMP (CPU torch is 160 MB) plus ~1 GB installed.
    # 3 GB total leaves headroom. Check every filesystem pip writes to.
    local avail_kb need_gb=1
    if [[ "$WITH_AI" == "1" ]]; then need_gb=3; fi
    avail_kb="$(df --output=avail -k "$REPO_DIR" "$VENV" "$PIP_TMP" | tail -n +2 | sort -n | head -1 | tr -d ' ')"
    [[ "$avail_kb" -ge $((need_gb * 1048576)) ]] || fail_terminal "not enough free disk space (need ${need_gb} GB, have $((avail_kb / 1024)) MB)"
    if [[ "$NO_RESTART" != "1" ]]; then
        systemctl cat "$SERVICE" >/dev/null 2>&1 || fail_terminal "$SERVICE not installed"
        # The dashboard is checked and rolled back with the OWL: v3.26.0's
        # dashboard died on import while owl.service ran fine.
        if [[ "$PROFILE" == "owl" ]] && systemctl cat owl-dash.service >/dev/null 2>&1; then
            DASH_SERVICE="owl-dash.service"
        fi
    fi

    # --- Fetch + resolve ref -------------------------------------------------------
    write_status fetching
    log "Fetching origin..."
    git fetch --prune --tags origin

    if [[ "$REF" == "latest" ]]; then
        # awk reads everything (no early exit), so pipefail never sees a SIGPIPE
        REF="$(git tag -l 'v[0-9]*' --sort=-v:refname \
            | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !found { print; found = 1 }')"
        [[ -n "$REF" ]] || fail_terminal "no release tags (vX.Y.Z) on origin"
        log "Latest release: $REF"
    fi

    local ref_type=""
    if git ls-remote --exit-code --heads origin "$REF" >/dev/null 2>&1; then
        ref_type="branch"
    elif git ls-remote --exit-code --tags origin "$REF" >/dev/null 2>&1; then
        ref_type="tag"
    else
        fail_terminal "ref '$REF' not found on origin (branches and tags only)"
    fi

    local old_version old_branch old_commit
    old_version="$("$VENV/bin/python" -c 'import version; print(version.VERSION)' 2>/dev/null || echo unknown)"
    old_branch="$(git symbolic-ref -q --short HEAD || echo detached)"
    old_commit="$(git rev-parse --short HEAD)"
    FROM_DESC="${old_version}@${old_branch}/${old_commit}"
    log "Current: $FROM_DESC -> target: $REF ($ref_type)"

    # --- Release check -----------------------------------------------------------
    write_status verifying
    verify_release "$ref_type" "$old_version"

    # --- Rollback point ----------------------------------------------------------
    ROLLBACK_COMMIT="$(git rev-parse HEAD)"
    ROLLBACK_BRANCH="$(git symbolic-ref -q --short HEAD || true)"
    git tag -f "owl-pre-update-$TS" >/dev/null
    # Prune old rollback tags, keep newest 5
    git tag -l 'owl-pre-update-*' | sort | head -n -5 | xargs -r git tag -d >/dev/null

    BACKUP_DIR="$REPO_DIR/.update_backup/$TS"
    mkdir -p "$BACKUP_DIR"
    cp -a "$REPO_DIR/config/." "$BACKUP_DIR/"
    # Prune old backups, keep newest 3
    ls -1d "$REPO_DIR"/.update_backup/*/ 2>/dev/null | sort | head -n -3 | xargs -r rm -rf
    ROLLBACK_READY=1
    write_journal

    # --- Stash field config ---------------------------------------------------------
    write_status stashing
    STASHED=0
    # Refresh first: a tracked file that was only touched (same content, new
    # timestamp or mode) reads as modified to diff-index, then git stash
    # finds nothing to save and there is no stash@{0} to record. That ended
    # the update with "failed at ... git rev-parse -q --verify stash@{0}".
    git update-index -q --refresh >/dev/null 2>&1 || true
    if ! git diff-index --quiet HEAD --; then
        log "Stashing local modifications..."
        stash_before="$(git rev-parse -q --verify 'stash@{0}' || true)"
        git stash push -m "owl-update-$TS"
        stash_after="$(git rev-parse -q --verify 'stash@{0}' || true)"
        if [[ -n "$stash_after" && "$stash_after" != "$stash_before" ]]; then
            STASHED=1
            STASH_SHA="$stash_after"
            write_journal
        else
            log "Nothing needed stashing"
        fi
    fi

    # --- Checkout -------------------------------------------------------------------
    write_status checking_out
    CHANGES_MADE=1
    if [[ "$ref_type" == "branch" ]]; then
        log "Checking out branch $REF (reset to origin/$REF)..."
        git checkout -B "$REF" "origin/$REF"
    else
        log "Checking out tag $REF (detached)..."
        git checkout --detach "refs/tags/$REF"
    fi

    # --- Restore field config ---------------------------------------------------------
    if [[ "$STASHED" == "1" ]]; then
        write_status restoring_config
        log "Re-applying field config..."
        local stash_sha
        stash_sha="$(git rev-parse -q --verify stash@{0} || true)"
        log "Stash SHA: $stash_sha"
        if ! git stash pop; then
            resolve_stash_conflicts
        fi
        # No unmerged paths may remain.
        if [[ -n "$(git diff --name-only --diff-filter=U)" ]]; then
            log "ERROR: unresolved conflicts remain"
            false  # -> ERR trap -> rollback
        fi
        # Pop-on-conflict keeps the entry; drop it if it's still there.
        if git rev-parse -q --verify stash@{0} >/dev/null 2>&1 \
           && [[ "$(git rev-parse -q --verify stash@{0})" == "$stash_sha" ]]; then
            git stash drop >/dev/null
        fi
        # Fleet steady state: field config as plain working-tree modifications.
        git restore --staged -- .
        STASH_SHA=""
        write_journal
    fi

    # --- Dependencies ---------------------------------------------------------------
    write_status installing_deps
    log "Installing Python dependencies ($REQUIREMENTS)..."
    pip_install_locked "$REPO_DIR/${REQUIREMENTS%.txt}.lock" -r "$REPO_DIR/$REQUIREMENTS"
    if [[ "$WITH_AI" == "1" ]]; then
        if [[ ! -f "$REPO_DIR/requirements-gog.txt" ]]; then
            log "ERROR: requirements-gog.txt not found on $REF"
            false  # -> ERR trap -> rollback
        fi
        log "Installing AI (requirements-gog.txt). This can take 20 minutes or more..."
        install_ai_deps
        if [[ "$WITH_HAILO" == "1" ]]; then
            if [[ ! -x "$HAILO_HELPER" ]]; then
                log "ERROR: $HAILO_HELPER is missing. Run: sudo bash ~/owl/tools/model_support_setup.sh"
                false  # -> ERR trap -> rollback
            fi
            log "Setting up the Hailo (driver, runtime, PCIe settings)..."
            sudo -n "$HAILO_HELPER" 2>&1 | while IFS= read -r line; do log "$line"; done
            [[ "${PIPESTATUS[0]}" == "0" ]] || { log "ERROR: Hailo set-up failed (see the lines above)"; false; }
        fi
    elif [[ "$PROFILE" == "owl" && -f "$REPO_DIR/requirements-gog.txt" ]] \
       && "$VENV/bin/python" -c 'import ultralytics' >/dev/null 2>&1; then
        # Same path as Install AI: TMPDIR on disk, versions held, CPU check.
        log "Green-on-Green detected — updating GoG dependencies..."
        install_ai_deps
    fi

    local new_version new_commit
    new_version="$("$VENV/bin/python" -c 'import version; print(version.VERSION)' 2>/dev/null || echo unknown)"
    new_commit="$(git rev-parse --short HEAD)"
    TO_DESC="${new_version}@${REF}/${new_commit}"
    log "Updated tree: $TO_DESC"

    # --- Import check -------------------------------------------------------------------
    # Every repo module the services import must be on disk. Older refs
    # predate the checker; their health check still runs.
    if [[ -f "$REPO_DIR/tools/import_check.py" ]]; then
        write_status import_check
        log "Checking the new code imports..."
        local entries=(owl.py controller/standalone/standalone.py)
        # The first-boot setup app runs as root on factory units; a broken
        # import there leaves a new OWL unprovisionable
        if [[ -f "$REPO_DIR/controller/setup/setup_app.py" ]]; then
            entries+=(controller/setup/setup_app.py)
        fi
        if [[ "$PROFILE" == "controller" ]]; then entries=(controller/networked/networked.py); fi
        "$VENV/bin/python" "$REPO_DIR/tools/import_check.py" "${entries[@]}"
    fi

    # --- Wired Ethernet -----------------------------------------------------------
    # Units cleaned by dev/clean.sh before 2026-10-19 lost their wired profile
    # for good; an update is the one thing that reaches them. Never fatal.
    if [[ -f "$REPO_DIR/tools/ensure_wired.sh" ]]; then
        bash "$REPO_DIR/tools/ensure_wired.sh" 2>&1 | while IFS= read -r line; do log "$line"; done || true
    fi

    # --- Restart + health check --------------------------------------------------------
    if [[ "$NO_RESTART" == "1" ]]; then
        log "Skipping service restart (--no-restart)."
        clear_journal
        write_status complete
        log "Update complete: $FROM_DESC -> $TO_DESC (service NOT restarted)"
        prune_logs
        return 0
    fi

    if [[ "$UNATTENDED" != "1" && "$ASSUME_YES" != "1" ]]; then
        read -r -p "Restart $SERVICE now? [Y/n]: " yn
        if [[ "$yn" =~ ^[Nn] ]]; then
            clear_journal
            write_status complete
            log "Update complete: $FROM_DESC -> $TO_DESC (restart skipped by user)"
            prune_logs
            return 0
        fi
    fi

    # This script runs in its own transient unit, so restarting the
    # dashboard (which launched it) does not stop it.
    local units=("$SERVICE") unit
    if [[ -n "$DASH_SERVICE" ]]; then units+=("$DASH_SERVICE"); fi
    write_status restarting
    for unit in "${units[@]}"; do
        log "Restarting $unit..."
        sudo -n systemctl restart "$unit"
    done

    write_status health_check
    log "Health check..."
    local i active
    for unit in "${units[@]}"; do
        active=0
        for i in $(seq 1 10); do
            if systemctl is-active --quiet "$unit"; then active=1; break; fi
            sleep 3
        done
        if [[ "$active" != "1" ]]; then
            log "ERROR: $unit not active 30s after restart"
            false  # -> ERR trap -> rollback
        fi
    done
    # Crash-loop detection: Restart=always makes is-active flap back to
    # active, but each crash increments NRestarts.
    local -A base_restarts
    for unit in "${units[@]}"; do
        base_restarts[$unit]="$(systemctl show -p NRestarts --value "$unit")"
    done
    for i in $(seq 1 10); do
        sleep 3
        for unit in "${units[@]}"; do
            if ! systemctl is-active --quiet "$unit" \
               || [[ "$(systemctl show -p NRestarts --value "$unit")" != "${base_restarts[$unit]}" ]]; then
                log "ERROR: $unit unstable after restart (crash loop detected)"
                false  # -> ERR trap -> rollback
            fi
        done
    done

    clear_journal
    write_status complete
    log "Update complete: $FROM_DESC -> $TO_DESC"
    prune_logs
    if [[ "$WITH_HAILO" == "1" ]]; then
        # The Hailo driver and the PCIe settings only take effect after a reboot
        log "Rebooting so the Hailo driver loads..."
        sleep 5
        sudo -n reboot || log "WARNING: reboot failed: restart the OWL to finish the Hailo set-up"
    fi
}

# Stash-pop conflict policy. During stash pop: ours = new upstream HEAD,
# theirs = the stash (field config).
resolve_stash_conflicts() {
    log "Stash pop reported conflicts — applying resolution policy..."
    local line code p
    while IFS= read -r line; do
        code="${line:0:2}"
        p="${line:3}"
        case "$code" in
            UU)
                if [[ "$p" == config/*.ini || "$p" == config/active_config.txt ]]; then
                    log "  keep field values: $p"
                    git checkout --theirs -- "$p"
                    git add -- "$p"
                else
                    log "  unresolvable content conflict: $p"
                    false  # -> ERR trap -> rollback
                fi
                ;;
            UD)
                # Stash recorded deletion, upstream added/modified => new upstream file.
                log "  keep upstream file: $p"
                git checkout --ours -- "$p"
                git add -- "$p"
                ;;
            DU|AA|AU|UA)
                log "  unresolvable conflict ($code): $p"
                false  # -> ERR trap -> rollback
                ;;
        esac
    done < <(git status --porcelain=v1 | grep -E '^(UU|UD|DU|AA|AU|UA) ' || true)
}

prune_logs() {
    ls -1 "$LOG_DIR"/owl_update_*.log 2>/dev/null | sort | head -n -10 | xargs -r rm -f
}

main "$@"
