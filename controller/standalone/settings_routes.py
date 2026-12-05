"""
Device-settings routes for the standalone dashboard.

Network reconfig, password changes, and power control for the phone app.
Mutating routes require the per-device token minted at provisioning
(CONTROLLER.ini [Security] device_token) via the X-Device-Token header.

Token semantics (3.30):
- No token can be read -> 403 device_token_missing. Never "no token, so
  allowed": the dashboard creates a token at start when its settings file
  has none (ensure_device_token), so the guard is always on.
- Token present + wrong/missing header -> 403.
- NO localhost bypass: nginx proxies every request from 127.0.0.1, so a
  bypass would neuter the auth entirely.

Built as a blueprint factory (like setup_app.create_app) so tests can
exercise it against a bare Flask app with injected fakes.
"""

import configparser
import functools
import hashlib
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from flask import Blueprint, g, jsonify, request

from utils.network_manager import NetworkManagerError
from utils import software_update
from utils import cloud_provision
from utils import security_log
from utils.device_identity import read_identity
from utils.internet_probe import probe_internet
from controller.standalone.network_settings import (
    SWITCH_DELAY_S, TEMP_CON_NAME, TEMP_REVERT_DELAY_S, TEMP_TTL_S)

PASSWORD_HELPER = '/usr/local/sbin/owl-set-user-password'
# Root-owned helpers installed by tools/ce_hardening_setup.sh (3.30). They
# take a fixed word or nothing, never a path or a value from the request.
SSH_HELPER = '/usr/local/sbin/owl-ssh-switch'
ERASE_HELPER = '/usr/local/sbin/owl-erase'
ERASE_CONFIRM_WORD = 'erase'
ERASE_NO_WAY_BACK = 3         # owl-erase request: no setup hotspot and no cable
ERASE_UPDATE_RUNNING = 4      # owl-erase request: an update is part-way
FIRSTBOOT_UNIT = '/etc/systemd/system/owl-firstboot.service'
SSH_ENABLED_LINKS = ('/etc/systemd/system/multi-user.target.wants/ssh.service',
                     '/etc/systemd/system/sockets.target.wants/ssh.socket')
HARDENING_MISSING_ERROR = 'Security settings not installed. Run: sudo bash ~/owl/tools/ce_hardening_setup.sh'
MIN_PASSWORD_LENGTH = 8
HOTSPOT_APPLY_DELAY_S = 5   # lets the 202 reach the phone before the AP re-keys
POWER_DELAY_S = 3           # lets the response flush before shutdown/reboot
POWER_BACKSTOP_DELAY_S = 10  # direct sudo backstop after a successful MQTT send

PERMISSIONS_MISSING_ERROR = ('Device settings permissions not installed. '
                             'Re-run controller/shared/setup.sh on the OWL.')
UPDATE_PERMISSIONS_MISSING_ERROR = ('Software update permissions not installed. '
                                    'Re-run controller/shared/setup.sh on the OWL.')

# owl_update.sh restarts and health-checks the dashboard itself since
# v3.26.1. An older updater copy (the one that installs this release) only
# restarts owl.service, so the status route restarts a dashboard that was
# running before the update began, once it has reported `complete`.
DASHBOARD_UNIT = 'owl-dash.service'
DASHBOARD_RESTART_DELAY_S = 2

# Token recovery brute-force guard: after this many wrong hotspot passwords,
# the route locks for TOKEN_RECOVERY_LOCK_S.
TOKEN_RECOVERY_MAX_FAILURES = 5
TOKEN_RECOVERY_LOCK_S = 300
# Wrong tries only count together when they are this close: an old mistake
# plus one typo months later must not lock pairing.
TOKEN_RECOVERY_FORGET_S = 900
# SHA-256 of the setup hotspot password every unit shared before 3.30. Kept as
# a hash so token recovery can still refuse it on a unit that has not moved
# off it, without the old password being written anywhere in the code.
OLD_SHARED_PSK_SHA256 = '59f7b34d09a3dfdb6c727c8d58e229ae5616201ea17264f4d159171b5d426cef'


def make_token_reader(controller_ini_path):
    """Return a zero-arg callable yielding the current device token (or None).

    mtime-cached: CONTROLLER.ini is only re-parsed when it changes, so
    per-request calls cost one stat().
    """
    cache = {'mtime': None, 'token': None}

    def read_token():
        try:
            mtime = os.path.getmtime(controller_ini_path)
        except OSError:
            cache['mtime'] = None
            cache['token'] = None
            return None
        if mtime != cache['mtime']:
            config = configparser.ConfigParser()
            read_ok = config.read(controller_ini_path)
            if not read_ok:
                # configparser silently skips unreadable files: no token can
                # be read, so every maintenance route answers 403 until the
                # file is readable again. Shout once per mtime change.
                logging.getLogger(__name__).error(
                    "CONTROLLER.ini exists but could not be read (check "
                    "ownership/permissions: ls -l %s) - maintenance routes "
                    "are refused until it can", controller_ini_path)
            cache['token'] = config.get('Security', 'device_token',
                                        fallback=None) or None
            cache['mtime'] = mtime
        return cache['token']

    return read_token


DEVICE_TOKEN_MISSING_DETAIL = (
    'No device token. Restart the OWL. If it stays, run: '
    'sudo chown owl:owl ~/owl/config/CONTROLLER.ini')


def device_token_missing():
    """The 403 every maintenance route gives when no token can be read."""
    return jsonify({'success': False, 'error': 'device_token_missing',
                    'detail': DEVICE_TOKEN_MISSING_DETAIL}), 403


def ensure_device_token(controller_ini_path):
    """Give a settings file that has no device token one. True when created.

    Called when the dashboard starts, so the guard is on for every unit: an
    OWL set up before tokens existed gets one here and the app earns it with
    the hotspot password (POST /api/settings/token), as it does after a
    reset. A missing or unreadable file is left alone (the routes answer 403
    and say why). Edited as text: configparser would drop the comments.
    """
    path = Path(controller_ini_path)
    try:
        text = path.read_text(encoding='utf-8')
        config = configparser.ConfigParser()
        config.read_string(text)
    except (OSError, UnicodeDecodeError, configparser.Error):
        return False
    if config.get('Security', 'device_token', fallback=''):
        return False
    lines = text.splitlines()
    token_line = f'device_token = {secrets.token_urlsafe(32)}'
    for i, line in enumerate(lines):
        if line.strip() == '[Security]':
            # drop an empty 'device_token =' so the key is not there twice
            lines = [kept for kept in lines
                     if kept.split('=')[0].strip() != 'device_token']
            lines.insert(lines.index(line) + 1, token_line)
            break
    else:
        lines += ['', '[Security]', token_line]
    tmp = path.with_name(path.name + '.tmp')
    try:
        tmp.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except OSError as e:
        logging.getLogger(__name__).error(
            "Could not write a device token to %s: %s", controller_ini_path, e)
        return False
    logging.getLogger(__name__).info("Device token created in CONTROLLER.ini [Security]")
    return True


def check_device_token(token_reader):
    """Shared guard body: a 403 Flask response when no device token can be
    read, or the request's X-Device-Token doesn't match it; None when the
    request may proceed."""
    expected = token_reader() if token_reader else None
    if not expected:
        _token_refused('no_token_on_unit')
        return device_token_missing()
    provided = request.headers.get('X-Device-Token', '')
    if not secrets.compare_digest(provided.encode('utf-8'), expected.encode('utf-8')):
        _token_refused('wrong' if provided else 'missing')
        return jsonify({'success': False,
                        'error': 'Invalid or missing device token'}), 403
    return None


def _token_refused(reason):
    """Security log: a guarded route refused a request. The after-request
    hook then leaves this request alone (one entry, not two)."""
    security_log.record('device_token', 'refused', 'dashboard', reason=reason,
                        route=request.path, address=request.remote_addr)
    g.security_logged = True


def ssh_enabled():
    """True when SSH starts at boot, False when it is switched off, None where
    that cannot be told (not a systemd Linux). Two file checks: the dashboard
    asks every couple of seconds."""
    if not os.path.isdir('/etc/systemd/system'):
        return None
    return any(os.path.islink(link) for link in SSH_ENABLED_LINKS)


def _git_info():
    """{'branch', 'commit'} of the running checkout; empty when git is
    unavailable. Computed once per process: it restarts after an update."""
    try:
        from version import SystemInfo
        return dict(SystemInfo.get_git_info() or {})
    except Exception:
        return {}


def _software_version():
    try:
        from version import VERSION
        return str(VERSION)
    except Exception:
        return None


def require_device_token(token_reader):
    """Decorator factory wrapping check_device_token."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            denied = check_device_token(token_reader)
            if denied is not None:
                return denied
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def create_settings_blueprint(manager, token_reader, mqtt_getter, logger=None,
                              controller_ini_path=None, owl_active_getter=None,
                              runner=subprocess.run,
                              timer_factory=threading.Timer,
                              internet_probe=None, update_state_getter=None,
                              status_path=None, popen=None,
                              dashboard_unit=DASHBOARD_UNIT,
                              process_started_at=None, git_info_getter=None,
                              firstboot_flag_path=None):
    """Build the device-settings blueprint.

    manager: NetworkSettingsManager (owns the nmcli wrapper as manager.nm)
    token_reader: callable -> current device token or None
    mqtt_getter: callable -> DashMQTTSubscriber or None
    controller_ini_path: used for the networked-mode join guard
    owl_active_getter: callable -> bool, is owl.service active (MQTT-first
        power path only works when owl.py is listening)
    runner/timer_factory: injectable for tests
    internet_probe: zero-arg callable -> utils.internet_probe result
    update_state_getter: zero-arg callable -> owl.py's published state (the
        data_transfer status gates an update)
    status_path/popen/dashboard_unit/process_started_at/git_info_getter:
        software-update plumbing (see /api/settings/update/*)
    firstboot_flag_path: the armed-unit flag (default as owl.py's); token
        recovery is refused while it exists
    """
    log = logger or logging.getLogger(__name__)
    bp = Blueprint('settings', __name__)
    guard = require_device_token(token_reader)

    probe = internet_probe or (lambda: probe_internet())
    update_status_file = (Path(status_path) if status_path
                          else software_update.status_path())
    started_at = (process_started_at if process_started_at is not None
                  else time.time())
    git_info = dict(git_info_getter() or {}) if git_info_getter else _git_info()
    restart_state = {'scheduled': False}

    def _fail(status, code, message):
        return jsonify({'success': False, 'error': message,
                        'code': code}), status

    def _network_mode():
        if not controller_ini_path:
            return 'standalone'
        config = configparser.ConfigParser()
        config.read(controller_ini_path)
        return config.get('Network', 'mode', fallback='standalone').strip().lower()

    def _nm_status():
        nm = manager.nm
        if not nm.is_supported():
            return {'mode': 'unknown', 'ssid': None, 'ip': None}
        try:
            return nm.status()
        except NetworkManagerError as e:
            return {'mode': 'unknown', 'ssid': None, 'ip': None,
                    'error': str(e)}

    # ------------------------------------------------------------------
    # Identity + cloud (OWL trust chain MVP)
    # ------------------------------------------------------------------
    @bp.route('/api/identity')
    def identity():
        # Public by design: the serial is on the label and in the hotspot
        # name, the public key is public. The app compares the fingerprint
        # with Noktura's record for this serial.
        return jsonify({'success': True, 'identity': read_identity(include_pem=True)})

    @bp.route('/api/settings/cloud/provision', methods=['POST'])
    @guard
    def cloud_provision_route():
        # Same payload the first-boot API takes at /setup/api/cloud/provision;
        # this one serves units that were set up before claiming, or that
        # need a rotated credential. Token-guarded like every mutating route
        # (403 device_token_missing on a unit with no readable token; the
        # app re-earns a token via /api/settings/token).
        data = request.get_json(silent=True) or {}
        try:
            cloud_provision.refuse_networked_owl(controller_ini_path)
            result = cloud_provision.provision(runner, data,
                                               controller_ini=controller_ini_path)
        except cloud_provision.NetworkedOwlRefused as e:
            return jsonify({'success': False, 'error': e.code, 'detail': str(e)}), 409
        except cloud_provision.CloudSiteConflict as e:
            return jsonify({'success': False, 'error': 'cloud_site_conflict',
                            'detail': str(e), 'existing_site': e.existing_site}), 409
        except ValueError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        except cloud_provision.CloudProvisionError as e:
            return jsonify({'success': False, 'error': str(e),
                            'detail': e.detail}), 500
        return jsonify({'success': True, 'cloud': result})

    # ------------------------------------------------------------------
    # Network
    # ------------------------------------------------------------------
    @bp.route('/api/settings/network/status')
    def network_status():
        return jsonify({'success': True, 'network': _nm_status(),
                        'switch': manager.result()})

    @bp.route('/api/settings/network/scan', methods=['POST'])
    @guard
    def network_scan():
        data = request.get_json(silent=True) or {}
        rescan = bool(data.get('rescan', True))
        mode = _nm_status().get('mode')
        if mode == 'hotspot' and rescan:
            # The radio cannot scan in AP mode: cycle it in the background.
            # The phone drops for ~15 s and re-fetches results afterwards.
            manager.start_hotspot_scan()
            return jsonify({'success': True, 'state': 'scanning',
                            'warning': 'hotspot_cycles'}), 202
        try:
            networks = manager.scan_client(rescan=rescan)
        except NetworkManagerError as e:
            return jsonify({'success': False, 'error': str(e)}), 500
        return jsonify({'success': True, 'networks': networks,
                        'scanned_at': manager.scanned_at})

    @bp.route('/api/settings/network/scan')
    def network_scan_results():
        results = manager.scan_results()
        results['success'] = True
        return jsonify(results)

    @bp.route('/api/settings/network/join', methods=['POST'])
    @guard
    def network_join():
        data = request.get_json(silent=True) or {}
        ssid = (data.get('ssid') or '').strip()
        password = data.get('password') or ''
        temporary = bool(data.get('temporary', False))
        wait_s = data.get('wait_s')
        if not ssid:
            return jsonify({'success': False, 'error': 'ssid is required'}), 400
        if password and len(password) < MIN_PASSWORD_LENGTH:
            return jsonify({'success': False,
                            'error': 'WiFi passwords are at least 8 characters'}), 400
        if _network_mode() == 'networked':
            # Fleet OWLs hold controller-assigned static IPs; changing the
            # network here would break rig membership. The rig controller
            # owns that flow.
            return jsonify({'success': False,
                            'error': 'This OWL is part of a rig. Manage its '
                                     'network from the rig controller.'}), 409
        try:
            if temporary:
                # Phone-hotspot internet session: throwaway profile, long
                # retry window, watchdog-ended (see NetworkSettingsManager)
                manager.request_join(ssid, password or None, temporary=True,
                                     wait_s=wait_s)
            else:
                # Made at the OWL itself (kiosk): nothing to wait for
                manager.request_join(ssid, password or None,
                                     confirm_now=request.remote_addr in ('127.0.0.1', '::1'))
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 409
        except NetworkManagerError as e:
            return jsonify({'success': False, 'error': str(e)}), 500
        body = {
            'success': True,
            'state': 'pending',
            'switch_delay_s': SWITCH_DELAY_S,
            'verify': {'hostname': f'{socket.gethostname()}.local',
                       'port': 443},
        }
        if temporary:
            body.update({'temporary': True, 'wait_s': manager.wait_s,
                         'ttl_s': TEMP_TTL_S, 'con_name': TEMP_CON_NAME})
        return jsonify(body), 202

    @bp.route('/api/settings/network/result')
    def network_result():
        return jsonify(manager.result())

    @bp.route('/api/settings/network/confirm', methods=['POST'])
    @guard
    def network_confirm():
        """Keep the network just joined. Any request from that network's
        subnet does the same; without either it reverts after CONFIRM_S."""
        return jsonify({'success': True, 'confirmed': manager.confirm() or manager.confirmed})

    @bp.before_app_request
    def _confirm_from_new_network():
        # The phone reached the OWL over the network it just joined: it works
        try:
            manager.confirm_from(request.remote_addr)
        except Exception as e:
            log.warning(f"Network confirm check failed: {e}")

    @bp.route('/api/settings/network/cancel', methods=['POST'])
    @guard
    def network_cancel():
        try:
            manager.cancel()
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 409
        return jsonify({'success': True})

    @bp.route('/api/settings/network/revert', methods=['POST'])
    @guard
    def network_revert():
        """End a temporary (phone-hotspot) session: back to the OWL's own
        hotspot, throwaway profile deleted. 202: the teardown runs after
        a short delay so this response reaches the phone over the tether."""
        try:
            outcome = manager.revert()
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 409
        return jsonify({'success': True, 'state': outcome,
                        'delay_s': TEMP_REVERT_DELAY_S}), 202

    @bp.route('/api/settings/internet')
    def internet_status():
        """Default route + one ping; ~4.5 s worst case."""
        return jsonify({'success': True, 'internet': probe()})

    # ------------------------------------------------------------------
    # Software update (owl_update.sh in a transient systemd unit)
    # ------------------------------------------------------------------
    def _default_ref():
        # The newest vX.Y.Z tag (owl_update.sh resolves it). A branch tip is
        # whatever was pushed last: v3.26.0 reached a unit that way untagged
        # and broken. Branches stay one explicit `ref` away.
        return software_update.DEFAULT_REF

    def _version_payload():
        return {'version': _software_version(),
                'git': {'branch': git_info.get('branch'),
                        'commit': git_info.get('commit')}}

    def _launch_update(ref, with_ai=False, with_hailo=False):
        """Checks, then owl_update.sh in its transient unit. Shared by
        Update and Install AI, which is the same update plus --with-ai."""
        if not software_update.valid_ref(ref):
            return _fail(400, 'invalid_ref', f'Invalid ref: {ref!r}')
        current = software_update.read_status(update_status_file)
        if software_update.in_progress(current):
            return _fail(409, 'in_progress',
                         f"Update already in progress (status: {current['status']})")
        state = (update_state_getter() if update_state_getter else None) or {}
        transfer = (state.get('data_transfer') or {}).get('status', 'idle')
        if transfer not in ('idle', 'complete', 'error'):
            return _fail(409, 'data_transfer_busy',
                         f'Data transfer in progress (status: {transfer})')
        if not probe().get('reachable'):
            return _fail(409, 'no_internet',
                         'The OWL has no internet connection')
        request_id = secrets.token_hex(8)
        argv = software_update.update_argv(ref, request_id,
                                           status_file=update_status_file,
                                           with_ai=with_ai, with_hailo=with_hailo)
        if not software_update.sudo_permits(argv, runner):
            return _fail(503, 'permissions_missing',
                         UPDATE_PERMISSIONS_MISSING_ERROR)
        try:
            software_update.write_seed_status(update_status_file, request_id, ref)
            software_update.launch(argv, popen)
        except Exception as e:
            log.error(f"Software update failed to launch: {e}")
            # Not 'starting' any more: the next attempt must not be refused
            try:
                software_update.write_seed_status(update_status_file, request_id, ref,
                                                  status='error',
                                                  error=f'Failed to launch the updater: {e}')
            except OSError:
                pass
            return _fail(500, 'launch_failed',
                         f'Failed to launch the updater: {e}')
        log.warning(f"Software update launched from dashboard: ref={ref} "
                    f"request_id={request_id} with_ai={with_ai}")
        return jsonify({'success': True, 'request_id': request_id, 'ref': ref,
                        'with_ai': with_ai, 'with_hailo': with_hailo, 'status': 'starting'}), 202

    @bp.route('/api/settings/update/start', methods=['POST'])
    @guard
    def update_start():
        data = request.get_json(silent=True) or {}
        return _launch_update(str(data.get('ref') or _default_ref()))

    @bp.route('/api/ai/install', methods=['POST'])
    @guard
    def ai_install():
        """Install AI (ultralytics, torch, ncnn): a software update to the
        latest release that also installs requirements-gog.txt. Progress is
        the update's: GET /api/settings/update/status. Needs internet."""
        return _launch_update(_default_ref(), with_ai=True)

    @bp.route('/api/ai/setup_hailo', methods=['POST'])
    @guard
    def ai_setup_hailo():
        """Set up the Hailo: Install AI plus the Hailo
        driver and runtime, then a reboot. Progress is the update's. Needs
        internet and the root helper tools/model_support_setup.sh installs:
        refused at once without it, not 20 minutes into the update."""
        if not software_update.hailo_helper_ready(runner):
            return _fail(503, 'hailo_setup_unavailable', software_update.HAILO_HELPER_MISSING_ERROR)
        return _launch_update(_default_ref(), with_ai=True, with_hailo=True)

    @bp.route('/api/settings/update/notes')
    @guard
    def update_notes():
        """What an update would install, for the app to show before the
        owner confirms: the target's version and its release notes, the
        security and privacy part separate so it can go first. ?ref= as for
        update/start (default: the latest release)."""
        ref = str(request.args.get('ref') or _default_ref())
        if not software_update.valid_ref(ref):
            return _fail(400, 'invalid_ref', f'Invalid ref: {ref!r}')
        target = software_update.update_target(ref, runner=runner)
        if target is None:
            return _fail(404, 'not_found',
                         'Release not found. Check the OWL is online')
        return jsonify(dict(target, success=True, installed=_software_version()))

    @bp.route('/api/settings/update/status')
    def update_status():
        """Mirror of the status file plus version/git. The first read of a
        fresh `complete` schedules the dashboard's own restart when this
        process predates the update (an older updater only restarts
        owl.service) so the caller sees it coming."""
        current = (software_update.read_status(update_status_file)
                   or software_update.idle_status())
        payload = {'success': True, 'update': current,
                   'dashboard_restart_pending': False}
        payload.update(_version_payload())
        # Started after the update began = already restarted onto new code
        restarted_by_update = bool(current['started_at']) and started_at > current['started_at']
        fresh_complete = (current['status'] == 'complete'
                          and current['updated_at'] > started_at
                          and not restarted_by_update)
        if fresh_complete and not restart_state['scheduled']:
            systemctl = shutil.which('systemctl') or '/usr/bin/systemctl'
            argv = ['/usr/bin/sudo', '-n', systemctl, 'restart', dashboard_unit]
            if software_update.sudo_permits(argv, runner):
                restart_state['scheduled'] = True

                def _restart_dashboard():
                    try:
                        runner(argv, capture_output=True, text=True, timeout=30)
                    except Exception as e:
                        log.error(f"Dashboard restart after update failed: {e}")

                timer = timer_factory(DASHBOARD_RESTART_DELAY_S, _restart_dashboard)
                timer.daemon = True
                timer.start()
                log.warning("Update complete: restarting the dashboard")
                payload['dashboard_restart_pending'] = True
            else:
                payload['warning'] = 'dashboard_restart_unavailable'
        elif fresh_complete:
            payload['dashboard_restart_pending'] = True
        return jsonify(payload)

    # ------------------------------------------------------------------
    # Passwords
    # ------------------------------------------------------------------
    @bp.route('/api/settings/password/user', methods=['POST'])
    @guard
    def set_user_password():
        data = request.get_json(silent=True) or {}
        password = data.get('password') or ''
        if len(password) < MIN_PASSWORD_LENGTH:
            return jsonify({'success': False,
                            'error': 'Password must be at least 8 characters'}), 400
        if not os.path.exists(PASSWORD_HELPER):
            return jsonify({'success': False,
                            'error': PERMISSIONS_MISSING_ERROR}), 503
        try:
            # Password travels on stdin only: never argv, never logged.
            result = runner(['/usr/bin/sudo', '-n', PASSWORD_HELPER],
                            input=password + '\n', capture_output=True,
                            text=True, timeout=15)
        except Exception as e:
            log.error(f"User password change failed: {type(e).__name__}")
            return jsonify({'success': False,
                            'error': 'Password change failed'}), 500
        if result.returncode != 0:
            error = (result.stderr or '').strip() or 'Password change failed'
            log.error(f"User password change failed: {error}")
            return jsonify({'success': False, 'error': error}), 500
        log.info("Pi user password changed via device settings")
        return jsonify({'success': True})

    @bp.route('/api/settings/password/hotspot', methods=['POST'])
    @guard
    def set_hotspot_password():
        data = request.get_json(silent=True) or {}
        password = data.get('password') or ''
        if len(password) < MIN_PASSWORD_LENGTH:
            return jsonify({'success': False,
                            'error': 'Password must be at least 8 characters'}), 400
        mode = _nm_status().get('mode')
        if mode == 'hotspot':
            # Re-keying restarts the AP and drops the phone, so the 202 must
            # reach it first (same delayed-switch trick as join).
            def _apply():
                try:
                    manager.nm.set_hotspot_password(password)
                    log.info("Hotspot password re-keyed")
                except Exception as e:
                    log.error(f"Delayed hotspot re-key failed: {e}")

            timer = timer_factory(HOTSPOT_APPLY_DELAY_S, _apply)
            timer.daemon = True
            timer.start()
            return jsonify({'success': True,
                            'applied_in_s': HOTSPOT_APPLY_DELAY_S}), 202
        try:
            # Client mode: the AP is dormant, so modify the profile only.
            # con up here would steal the radio from the client network.
            manager.nm.set_hotspot_password(password, reapply=False)
        except NetworkManagerError as e:
            return jsonify({'success': False, 'error': str(e)}), 500
        log.info("Hotspot password updated (profile only, AP dormant)")
        return jsonify({'success': True})

    # ------------------------------------------------------------------
    # Power
    # ------------------------------------------------------------------
    def _power_action(action):
        """MQTT-first (owl.py runs the sudo command with clean shutdown of
        detection); direct delayed sudo fallback when owl.py isn't there
        to hear the command.

        _send_command reports failure by RETURNING {'success': False} —
        it never raises — so the result dict must be inspected. Even on a
        successful send the direct path is armed as a delayed backstop:
        if the box is already going down it's a no-op, and it covers the
        case where owl.py received the command but its sudo failed
        silently."""
        binary = shutil.which(action) or f'/usr/sbin/{action}'
        argv = ['/usr/bin/sudo', '-n', binary]
        if action == 'shutdown':
            argv.append('now')

        def _arm_direct(delay_s):
            def _delayed():
                try:
                    result = runner(argv, capture_output=True, text=True,
                                    timeout=15)
                    if result.returncode != 0:
                        log.error(
                            f"Direct {action} failed "
                            f"(rc={result.returncode}): "
                            f"{(result.stderr or '').strip()}")
                except Exception as e:
                    log.error(f"Direct {action} failed: {e}")
            timer = timer_factory(delay_s, _delayed)
            timer.daemon = True
            timer.start()

        mqtt = mqtt_getter() if mqtt_getter else None
        owl_active = bool(owl_active_getter()) if owl_active_getter else False
        if mqtt and owl_active:
            try:
                result = mqtt._send_command(action)
            except Exception as e:
                result = {'success': False, 'error': str(e)}
            if isinstance(result, dict) and result.get('success'):
                _arm_direct(POWER_BACKSTOP_DELAY_S)
                return jsonify({'success': True, 'via': 'mqtt',
                                'backstop_delay_s': POWER_BACKSTOP_DELAY_S})
            error = (result.get('error', 'unknown error')
                     if isinstance(result, dict) else result)
            log.error(f"MQTT {action} failed, using direct path: {error}")

        _arm_direct(POWER_DELAY_S)
        return jsonify({'success': True, 'via': 'direct',
                        'delay_s': POWER_DELAY_S})

    # ------------------------------------------------------------------
    # Security event log (3.30)
    # ------------------------------------------------------------------
    @bp.after_app_request
    def _security_event(response):
        # Every route of this dashboard, not only this blueprint's: the
        # routes and their events are one table in utils/security_log.py
        if not g.get('security_logged'):
            security_log.http_event(request.method, request.path, response.status_code,
                                    address=request.remote_addr)
        return response

    @bp.route('/api/settings/security-log')
    @guard
    def security_events():
        return jsonify({'success': True,
                        'entries': security_log.latest(request.args.get('limit'))})

    # ------------------------------------------------------------------
    # SSH switch (3.30). Ships on; the owner turns it off here.
    # ------------------------------------------------------------------
    @bp.route('/api/settings/ssh', methods=['POST'])
    @guard
    def set_ssh():
        data = request.get_json(silent=True) or {}
        if not isinstance(data.get('enabled'), bool):
            return jsonify({'success': False,
                            'error': 'enabled must be true or false'}), 400
        word = 'on' if data['enabled'] else 'off'
        if not os.path.exists(SSH_HELPER):
            return jsonify({'success': False, 'error': HARDENING_MISSING_ERROR}), 503
        try:
            result = runner(['/usr/bin/sudo', '-n', SSH_HELPER, word],
                            capture_output=True, text=True, timeout=30)
        except Exception as e:
            log.error(f"SSH switch failed: {type(e).__name__}")
            return jsonify({'success': False, 'error': 'Could not switch SSH'}), 500
        if result.returncode != 0:
            error = (result.stderr or '').strip() or 'Could not switch SSH'
            log.error(f"SSH switch failed: {error}")
            return jsonify({'success': False, 'error': error}), 500
        log.info(f"SSH switched {word} via device settings")
        g.security_logged = True
        security_log.record('ssh_switch', 'ok', 'dashboard', state=word)
        return jsonify({'success': True, 'ssh_enabled': data['enabled']})

    # ------------------------------------------------------------------
    # Debian security updates (3.30, factory units). They install at the
    # next start; "Not next time" in the app skips one start.
    # ------------------------------------------------------------------
    # Beside the update status file, so both follow the OWL folder
    os_skip_file = os.path.join(os.path.dirname(os.path.abspath(update_status_file)),
                                software_update.OS_UPDATES_SKIP_NAME)

    @bp.route('/api/settings/os-updates')
    def os_updates_status():
        return jsonify(dict(software_update.os_updates_status(skip_path=os_skip_file),
                            success=True))

    @bp.route('/api/settings/os-updates/postpone', methods=['POST'])
    @guard
    def os_updates_postpone():
        try:
            return jsonify(dict(software_update.postpone_os_updates(skip_path=os_skip_file),
                                success=True))
        except software_update.CannotPostpone:
            return _fail(409, 'cannot_postpone',
                         'Nothing to postpone')
        except OSError as e:
            log.error(f"Could not postpone OS updates: {type(e).__name__}")
            return _fail(500, 'postpone_failed', 'Could not postpone the updates')

    # ------------------------------------------------------------------
    # Erase everything (3.30). The route only asks: the root helper checks
    # there is a way back in, leaves a marker and restarts the unit, and
    # the erase itself runs at that start, before the OWL and this
    # dashboard (tools/ce_hardening_setup.sh, tools/erase_user_data.py).
    # ------------------------------------------------------------------
    @bp.route('/api/settings/erase', methods=['POST'])
    @guard
    def erase_everything():
        data = request.get_json(silent=True) or {}
        if str(data.get('confirm') or '').strip().lower() != ERASE_CONFIRM_WORD:
            return _fail(400, 'confirm_needed',
                         f'Type {ERASE_CONFIRM_WORD} to confirm')
        if not os.path.exists(ERASE_HELPER):
            return _fail(503, 'hardening_missing', HARDENING_MISSING_ERROR)
        try:
            result = runner(['/usr/bin/sudo', '-n', ERASE_HELPER, 'request'],
                            capture_output=True, text=True, timeout=30)
        except Exception as e:
            log.error(f"Erase request failed: {type(e).__name__}")
            return _fail(500, 'erase_failed', 'Erase did not start')
        if result.returncode == ERASE_UPDATE_RUNNING:
            return _fail(409, 'update_in_progress', 'Update in progress, try again later')
        if result.returncode == ERASE_NO_WAY_BACK:
            return _fail(409, 'no_way_back',
                         'No hotspot and no cable. Connect a cable, try again')
        if result.returncode != 0:
            log.error(f"Erase request failed: {(result.stderr or '').strip()}")
            return _fail(500, 'erase_failed', 'Erase did not start')
        log.warning("Erase everything requested via device settings; restarting")
        # armed: the unit comes back in first setup (it has the setup
        # service). Without it, it comes back as an ordinary dashboard.
        return jsonify({'success': True, 'restarting_in_s': 3,
                        'armed': os.path.exists(FIRSTBOOT_UNIT)}), 202

    @bp.route('/api/system/shutdown', methods=['POST'])
    @guard
    def system_shutdown():
        return _power_action('shutdown')

    @bp.route('/api/system/reboot', methods=['POST'])
    @guard
    def system_reboot():
        return _power_action('reboot')

    # ------------------------------------------------------------------
    # Token recovery
    # ------------------------------------------------------------------
    # An app that lost its stored token (OWL deleted/re-added in the app,
    # phone replaced, token rotated by re-provisioning) can re-earn it by
    # proving it knows the hotspot password — the same trust level the
    # token was originally granted under. Deliberately NOT token-guarded.
    recovery_lock = {'failures': 0, 'lock_until': 0.0, 'last_failure': 0.0}

    firstboot_flag = Path(firstboot_flag_path or os.environ.get(
        'OWL_FIRSTBOOT_FLAG', '/boot/firmware/owl-firstboot.flag'))

    @bp.route('/api/settings/token', methods=['POST'])
    def recover_token():
        # An armed unit has no token to recover yet: the first-boot setup
        # API hands it to the phone that finishes setup.
        if firstboot_flag.exists():
            return jsonify({'success': False, 'error': 'setup_in_progress',
                            'detail': 'Finish first-boot setup in the OWL app first.'}), 409
        now = time.time()
        if now < recovery_lock['lock_until']:
            wait_s = int(recovery_lock['lock_until'] - now) + 1
            return jsonify({'success': False,
                            'error': f'Too many attempts. Try again in {wait_s} s'}), 429

        data = request.get_json(silent=True) or {}
        provided = str(data.get('hotspot_password') or '')
        if not provided:
            return jsonify({'success': False,
                            'error': 'hotspot_password is required'}), 400

        try:
            actual = manager.nm.get_hotspot_password()
        except Exception as e:
            log.error(f"Token recovery: could not read hotspot PSK: {e}")
            actual = None
        if not actual:
            return jsonify({'success': False,
                            'error': 'Could not verify the hotspot password '
                                     'on this OWL'}), 503
        # A unit set up in Wi-Fi or controller mode before 3.30 may still
        # have the setup password every OWL used to share on its fallback
        # hotspot. Knowing a password everyone knows proves nothing. (From
        # 3.30 each unit has its own, and the armed check above covers it.)
        if hashlib.sha256(actual.encode('utf-8')).hexdigest() == OLD_SHARED_PSK_SHA256:
            return jsonify({'success': False, 'error': 'setup_password',
                            'detail': 'This OWL still uses the setup hotspot '
                                      'password. Set a hotspot password first.'}), 409

        # bytes: compare_digest raises on a str with a non-ASCII character
        if not secrets.compare_digest(provided.encode('utf-8'), actual.encode('utf-8')):
            if now - recovery_lock['last_failure'] > TOKEN_RECOVERY_FORGET_S:
                recovery_lock['failures'] = 0
            recovery_lock['last_failure'] = now
            recovery_lock['failures'] += 1
            if recovery_lock['failures'] >= TOKEN_RECOVERY_MAX_FAILURES:
                recovery_lock['failures'] = 0
                recovery_lock['lock_until'] = now + TOKEN_RECOVERY_LOCK_S
            log.warning("Token recovery: wrong hotspot password")
            return jsonify({'success': False,
                            'error': 'Wrong hotspot password'}), 403

        recovery_lock['failures'] = 0
        token = token_reader() if token_reader else None
        if not token:
            # Nothing to hand over: say so, or the app and the kiosk would
            # read a success with no token as a wrong password.
            return jsonify({'success': False, 'error': 'device_token_missing',
                            'detail': DEVICE_TOKEN_MISSING_DETAIL}), 503
        log.info("Device token re-issued via hotspot-password verification")
        return jsonify({'success': True, 'device_token': token})

    return bp
