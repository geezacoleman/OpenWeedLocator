"""
First-boot state machine for the OWL setup service.

Owns the lifecycle of a factory-fresh (or factory-reset) OWL:

    [flag armed] boot
        AWAIT_PHONE   hotspot up, WiFi scan cached (scan requires AP down,
                      so it happens once at startup before any phone connects)
        IN_SETUP      first API request received
        wifi/join ->  PENDING --(switch_delay)--> SWITCHING
                          activated -> CONNECTED
                          failure   -> FAILED (client profile deleted,
                                       hotspot restored, phone retries)
        finish     ->  DONE (flag cleared, service exits; systemd
                       ConditionPathExists prevents restart)

State that must survive a mid-setup reboot (join result, chosen ssid)
is persisted to a small JSON file.
"""

import configparser
import json
import re
import logging
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from utils import cloud_provision
from utils.paths import home_dir

logger = logging.getLogger(__name__)

DEFAULT_FLAG_PATH = '/boot/firmware/owl-firstboot.flag'
DEFAULT_STATE_FILE = '/var/lib/owl/firstboot_state.json'
AVAHI_SERVICE_FILE = '/etc/avahi/services/owl-setup.service'
SETUP_PORT = int(os.environ.get('OWL_SETUP_PORT', 8088))

SWITCH_DELAY_S = 5          # grace period so the join HTTP response reaches the phone
ACTIVATE_TIMEOUT_S = 45     # how long nmcli waits for the client network
EXIT_DELAY_S = 1.0          # lets the finish response flush before the process exits
# Each arm is one setup run. The id lives in the flag file: the arm script
# and the dashboard's re-arm helper leave the flag empty, and the first start
# of a run writes a fresh id. Persisted state from another run is discarded,
# so a re-armed unit never resumes the previous customer's setup.
RUN_ID_PATTERN = r'^run-[0-9a-f]{12}$'
HOTSPOT_RETRY_S = 30        # retry cadence when the setup AP cannot come up
REVERT_HOTSPOT_ATTEMPTS = 3  # hotspot_up tries before a failed join gives up

# This unit's own setup hotspot password (3.30): random, root-only, printed on
# the claim card. Made by install_firstboot.sh (or written by the factory
# tool); this service, which runs as root, only reads it. Every start of an
# armed unit puts the hotspot back on it, which is how a re-arm or an erase
# restores this unit's password and never one that two units share.
# Replaced by a user-chosen password at finish(standalone).
SETUP_PASSWORD_FILE = '/etc/owl-identity/setup_psk'


def read_setup_password(path=None):
    """This unit's setup hotspot password, or None when it has none (armed
    before 3.30) or the file does not hold a Wi-Fi password."""
    try:
        with open(path or SETUP_PASSWORD_FILE, encoding='utf-8') as f:
            password = f.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    if 8 <= len(password) <= 63 and password.isascii() and password.isprintable():
        return password
    return None

# Production camera sensor — must match CAMERA_OVERLAY in
# install_firstboot.sh (the dtoverlay it writes to config.txt on CM5).
CAMERA_SENSOR = 'imx296'

AVAHI_SERVICE_XML = """<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">OWL Setup on %h</name>
  <service>
    <type>_owl-setup._tcp</type>
    <port>{port}</port>
  </service>
</service-group>
"""


def camera_diagnostics(system_runner=None):
    """Sensor-level camera triage for CM5 carriers (field debugging).

    setup_app's check_camera() answers "is owl.py serving frames"; this
    answers WHY not, distinguishing the two failure modes that look
    identical from the app ("no camera"):

      overlay_missing  the kernel never mentioned the sensor — the
                       dtoverlay is not in config.txt (or not under a
                       section matching the hardware). Fix config.txt,
                       don't debug hardware.
      probe_failed     the overlay loaded but the sensor probe failed;
                       error -121 (EREMOTEIO) means an I2C NACK — sensor
                       unpowered, wrong CSI port, or a hardware fault.

    Returns {'sensor', 'detected', 'status', 'detail'}.
    """
    runner = system_runner or FirstBootState._default_system_runner
    diag = {'sensor': CAMERA_SENSOR, 'detected': False,
            'status': 'unknown', 'detail': ''}

    try:
        result = runner(['rpicam-hello', '--list-cameras'], timeout=10)
        listing = f"{result.stdout or ''}\n{result.stderr or ''}"
        if CAMERA_SENSOR in listing:
            diag.update(detected=True, status='ok',
                        detail=f'{CAMERA_SENSOR} listed by rpicam-hello')
            return diag
    except FileNotFoundError:
        diag.update(status='no_rpicam',
                    detail='rpicam-hello not installed; camera stack missing')
        return diag
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("rpicam-hello failed: %s", e)
        # fall through — dmesg can still say whether the overlay loaded

    try:
        result = runner(['dmesg'], timeout=10)
        kernel_lines = [line for line in (result.stdout or '').splitlines()
                        if CAMERA_SENSOR in line.lower()]
    except (OSError, subprocess.TimeoutExpired) as e:
        diag.update(status='error', detail=f'dmesg unavailable ({e})')
        return diag

    if not kernel_lines:
        diag.update(
            status='overlay_missing',
            detail=f'no {CAMERA_SENSOR} kernel messages; the dtoverlay did '
                   f'not load; check /boot/firmware/config.txt (run '
                   f'install_firstboot.sh --camera-config)')
    elif any('-121' in line for line in kernel_lines):
        diag.update(
            status='probe_failed',
            detail=f'{CAMERA_SENSOR} probe error -121 (I2C NACK): overlay '
                   f'loaded but the sensor did not answer: unpowered, wrong '
                   f'CSI port, or hardware fault. Debug: pinctrl set 34/35 '
                   f'op dh, then i2cdetect -y 0 (expect 0x1a)')
    else:
        diag.update(status='probe_failed',
                    detail='kernel saw the sensor but rpicam-hello does not '
                           'list it: ' + kernel_lines[-1].strip())
    return diag


class FirstBootState:
    """Setup lifecycle: hotspot management, join handoff, teardown."""

    def __init__(self, network_manager, flag_path=None, state_file=None,
                 timer_factory=threading.Timer, system_runner=None,
                 exit_fn=None, controller_ini=None, hostname_getter=None,
                 cloud_runner=subprocess.run):
        self.nm = network_manager
        # subprocess.run-shaped: the cloud helper takes the credential on stdin
        self._cloud_runner = cloud_runner
        self.flag_path = Path(flag_path or os.environ.get('OWL_FIRSTBOOT_FLAG',
                                                          DEFAULT_FLAG_PATH))
        self.state_file = Path(state_file or os.environ.get('OWL_FIRSTBOOT_STATE',
                                                            DEFAULT_STATE_FILE))
        self.controller_ini = Path(controller_ini or home_dir('config', 'CONTROLLER.ini'))
        self._timer_factory = timer_factory
        self._system_runner = system_runner or self._default_system_runner
        self._exit_fn = exit_fn or (lambda: os._exit(self._exit_code))
        self._hostname_getter = hostname_getter or socket.gethostname
        self._lock = threading.Lock()
        self._exit_code = 0
        self.run_id = self._claim_run_id()
        self._resumable = False   # persisted join from THIS run was switching/connected

        self.state = 'await_phone'
        self.scan_cache = []
        self.scanned_at = None

        # Join result — persisted so it survives a mid-setup reboot
        self.wifi_state = 'idle'   # idle | pending | switching | connected | failed
        self.wifi_mode = None      # 'wifi' | 'controller'
        self.wifi_ssid = None
        self.wifi_ip = None
        self.wifi_error = None
        self.wifi_warning = None   # non-fatal problem on an otherwise good join
        self.join_device_id = None    # controller mode: assigned owl-N
        self.join_static_ip = None    # controller mode: assigned address
        self.prior_hostname = None    # controller mode: hostname before the join
        self._pending_password = None
        self._pending_join = None     # controller mode: full join params
        self.device_token = None      # minted at finish(), any mode
        # Cloud provisioning result — persisted so the app can see it after
        # a mid-setup reboot: {'device_id', 'portal_url', 'provisioned_at'}
        self.cloud = None
        self._load_persisted()

    @property
    def _controller_ini_backup(self):
        return Path(str(self.controller_ini) + '.pre-join.bak')

    @staticmethod
    def _default_system_runner(argv, timeout=15):
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _claim_run_id(self):
        """This setup run's id from the flag file, writing a new one when the
        flag is empty or holds anything else (a fresh arm). None without a
        flag (dev runs, tests)."""
        try:
            text = self.flag_path.read_text().strip()
        except OSError:
            return None
        if re.match(RUN_ID_PATTERN, text):
            return text
        run_id = 'run-' + secrets.token_hex(6)
        try:
            with open(self.flag_path, 'w') as f:
                f.write(run_id + '\n')
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            logger.warning("Could not record the setup run id in the flag: %s", e)
        logger.info("New first-boot setup run %s", run_id)
        # A controller-join backup from an earlier run must never be restored
        # over this unit's newer identity (device token, hostname)
        try:
            self._controller_ini_backup.unlink()
            logger.info("Removed a controller-join backup from an earlier setup run")
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Could not remove an old controller-join backup: %s", e)
        return run_id

    def _load_persisted(self):
        try:
            data = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        if data.get('run_id') != self.run_id:
            # A previous arm's state (its customer's network, its join):
            # never resume it
            logger.info("Discarding first-boot state from another setup run")
            try:
                self.state_file.unlink()
            except OSError:
                pass
            return
        self._resumable = data.get('wifi_state') in ('switching', 'connected')
        self.wifi_state = data.get('wifi_state', 'idle')
        self.wifi_mode = data.get('wifi_mode')
        self.wifi_ssid = data.get('wifi_ssid')
        self.wifi_ip = data.get('wifi_ip')
        self.wifi_error = data.get('wifi_error')
        self.wifi_warning = data.get('wifi_warning')
        self.join_device_id = data.get('join_device_id')
        self.join_static_ip = data.get('join_static_ip')
        self.prior_hostname = data.get('prior_hostname')
        cloud = data.get('cloud')
        self.cloud = cloud if isinstance(cloud, dict) else None
        # A reboot mid-switch means the outcome is unknown; startup() re-checks
        if self.wifi_state in ('pending', 'switching'):
            self.wifi_state = 'idle'

    def _persist(self):
        data = {'run_id': self.run_id,
                'wifi_state': self.wifi_state, 'wifi_mode': self.wifi_mode,
                'wifi_ssid': self.wifi_ssid,
                'wifi_ip': self.wifi_ip, 'wifi_error': self.wifi_error,
                'wifi_warning': self.wifi_warning,
                'join_device_id': self.join_device_id,
                'join_static_ip': self.join_static_ip,
                'prior_hostname': self.prior_hostname,
                'cloud': self.cloud,
                'updated_at': datetime.now(timezone.utc).isoformat()}
        # Atomic: a power cut mid-write used to leave half a file, which then
        # read as no state at all
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(self.state_file.name + '.tmp')
            with open(tmp, 'w') as f:
                f.write(json.dumps(data, indent=2))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
        except OSError as e:
            logger.warning("Could not persist first-boot state: %s", e)

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------
    def startup(self):
        """Bring the radio to a known state before serving requests.

        Scan requires the AP to be down (the radio cannot scan in AP
        mode), so: AP down -> scan -> cache -> AP up. Runs once, before
        any phone can be connected, so nobody gets dropped.
        """
        if not self.nm.is_supported():
            logger.warning("nmcli unavailable; running in dev mode (no radio control)")
            self.state = 'in_setup'
            return

        self._ensure_setup_surface()

        # Before the AP cycle below, so the hotspot the phone sees already
        # has them (see NetworkManager.ensure_hotspot_radio_settings)
        try:
            self.nm.ensure_hotspot_radio_settings()
        except Exception as e:
            logger.warning("Could not update hotspot radio settings: %s", e)

        # Mid-setup reboot after a successful join: the client profile
        # (priority 200) outranks the hotspot and reconnects on its own.
        try:
            status = self.nm.status()
        except Exception as e:
            logger.error("Could not read network status at startup: %s", e)
            status = {'mode': 'unknown', 'ssid': None, 'ip': None}
        # Only a join this run made counts: a re-armed unit that comes up on
        # last season's network must still offer the setup hotspot
        if status['mode'] == 'client' and self._resumable:
            logger.info("Booted onto client network '%s'; resuming setup",
                        status['ssid'])
            self.wifi_state = 'connected'
            self.wifi_ssid = status['ssid']
            self.wifi_ip = status['ip']
            self.state = 'in_setup'
            self._persist()
            return

        try:
            self.refresh_scan_cache()
        except Exception as e:
            logger.error("Startup WiFi scan failed (%s); continuing with an "
                         "empty scan cache", e)

        if not self._raise_setup_hotspot():
            self._schedule_hotspot_retry()
        self.state = 'await_phone'
        logger.info("First-boot hotspot up; %d networks cached", len(self.scan_cache))

    def _raise_setup_hotspot(self):
        """Put the hotspot on this unit's own setup password, which
        re-applies the profile and brings the AP up. Returns success instead
        of raising: a crash here would restart-loop the service with no AP
        for the phone to join, and retrying is the only self-service recovery
        an unattended unit has.

        A unit with no stored setup password (armed before 3.30) keeps the
        hotspot password it has: making a new one here would lock its owner
        out, because nobody would be shown it."""
        try:
            password = read_setup_password()
            if password:
                self.nm.set_hotspot_password(password)
            else:
                logger.warning("No setup password stored on this unit (%s); the hotspot "
                               "keeps the password it has", SETUP_PASSWORD_FILE)
                self.nm.hotspot_up()
            return True
        except Exception as e:
            logger.critical("Could not raise the setup hotspot: %s", e)
            return False

    def _schedule_hotspot_retry(self):
        """One retry chain at most (each failure path used to start its own,
        and the chains stacked up)."""
        if getattr(self, '_hotspot_timer', None) is not None:
            return
        logger.warning("Retrying setup hotspot in %ds", HOTSPOT_RETRY_S)
        timer = self._timer_factory(HOTSPOT_RETRY_S, self._hotspot_retry)
        timer.daemon = True
        self._hotspot_timer = timer
        timer.start()

    def _hotspot_retry(self):
        self._hotspot_timer = None
        # A join in progress (or completed) owns the radio — stop retrying
        if self.wifi_state in ('pending', 'switching', 'connected'):
            return
        if not self._raise_setup_hotspot():
            self._schedule_hotspot_retry()

    def _ensure_setup_surface(self):
        """Recreate what teardown removed, so touching the flag file from
        a PC is a complete re-arm (avahi advert + firewall rule)."""
        avahi_file = Path(AVAHI_SERVICE_FILE)
        try:
            if not avahi_file.exists():
                avahi_file.write_text(AVAHI_SERVICE_XML.format(port=SETUP_PORT))
                self._system_runner(['systemctl', 'reload', 'avahi-daemon'])
        except Exception as e:
            logger.warning("Could not write avahi service file: %s", e)
        try:
            self._system_runner(['ufw', 'allow', f'{SETUP_PORT}/tcp'])
        except Exception as e:
            logger.warning("Could not add ufw rule: %s", e)

    def refresh_scan_cache(self):
        """AP down -> rescan -> AP up. Drops any connected phone."""
        try:
            self.nm.hotspot_down()
            time.sleep(1)  # give the radio a moment to leave AP mode
            self.scan_cache = self.nm.scan(rescan=True)
            self.scanned_at = datetime.now(timezone.utc).isoformat()
        finally:
            try:
                self.nm.hotspot_up()
            except Exception as e:
                logger.error("Failed to restore hotspot after scan: %s", e)
        return self.scan_cache

    def mark_in_setup(self):
        if self.state == 'await_phone':
            self.state = 'in_setup'

    # ------------------------------------------------------------------
    # WiFi join handoff
    # ------------------------------------------------------------------
    def request_join(self, ssid, password):
        """Schedule the hotspot->client switch and return immediately.

        The HTTP 202 response must reach the phone before the hotspot
        drops, hence the delayed switch.
        """
        with self._lock:
            if self.wifi_state in ('pending', 'switching'):
                raise RuntimeError('A network switch is already in progress')
            self.wifi_state = 'pending'
            self.wifi_mode = 'wifi'
            self.wifi_ssid = ssid
            self.wifi_ip = None
            self.wifi_error = None
            self._pending_password = password
            self._persist()

        timer = self._timer_factory(SWITCH_DELAY_S, self._do_switch)
        timer.daemon = True
        timer.start()

    def request_join_controller(self, params):
        """Schedule the hotspot->rig-network switch for a controller join.

        params: {ssid, password, device_id, static_ip, gateway,
                 subnet_prefix, dns, broker_ip, broker_port,
                 broker_password} — produced by
        the controller's /api/fleet/reserve and validated by the route.
        """
        with self._lock:
            if self.wifi_state in ('pending', 'switching'):
                raise RuntimeError('A network switch is already in progress')
            self.wifi_state = 'pending'
            self.wifi_mode = 'controller'
            self.wifi_ssid = params['ssid']
            self.wifi_ip = None
            self.wifi_error = None
            self.join_device_id = params['device_id']
            self.join_static_ip = params['static_ip']
            self._pending_join = dict(params)
            self._persist()

        timer = self._timer_factory(SWITCH_DELAY_S, self._do_switch_controller)
        timer.daemon = True
        timer.start()

    def _allow_hotspot_autoconnect(self):
        """hotspot_down() blocked the hotspot's autoconnect until reboot;
        undo it so NetworkManager raises the hotspot if this network goes."""
        try:
            self.nm.allow_hotspot_autoconnect()
        except Exception as e:
            logger.warning("Could not re-enable hotspot autoconnect: %s", e)

    def _do_switch(self):
        with self._lock:
            ssid = self.wifi_ssid
            password = self._pending_password
            self._pending_password = None
            self.wifi_state = 'switching'
            self._persist()

        try:
            self.nm.add_wifi_connection(ssid, password)
            self.nm.hotspot_down()
            if self.nm.activate_connection(ssid, timeout=ACTIVATE_TIMEOUT_S):
                self._allow_hotspot_autoconnect()
                with self._lock:
                    self.wifi_state = 'connected'
                    self.wifi_ip = self.nm.get_ip4()
                    self._persist()
                logger.info("Joined '%s' (%s)", ssid, self.wifi_ip)
                return
            error = getattr(self.nm, 'last_error', 'error')
        except Exception as e:
            logger.error("Network switch failed: %s", e)
            error = getattr(e, 'kind', 'error')

        self._revert_to_hotspot(ssid, error)

    def _do_switch_controller(self):
        """Controller join: identity + config first, then the radio switch.

        Hostname and CONTROLLER.ini are deliberately NOT reverted on a
        failed switch — they describe the target state, the reservation is
        still held by the controller, and a retry re-runs only the switch.
        """
        with self._lock:
            params = self._pending_join or {}
            self._pending_join = None
            ssid = params.get('ssid')
            self.wifi_state = 'switching'
            self._persist()

        try:
            # Remember the pre-join identity so an abandoned wizard can be
            # rolled back (restore_hotspot). A retry must not overwrite it
            # with the already-applied owl-N name.
            if not self.prior_hostname:
                self.prior_hostname = self._hostname_getter()
                self._persist()
            self.nm.set_hostname(params['device_id'], self._system_runner)
            self._write_controller_ini(params)
        except Exception as e:
            logger.error("Controller-join preparation failed: %s", e)
            self._revert_to_hotspot(ssid, getattr(e, 'kind', 'error'),
                                    delete_profile=False)
            return

        try:
            self.nm.add_wifi_connection(
                ssid, params.get('password'),
                static_ip=params['static_ip'], gateway=params['gateway'],
                prefix=params.get('subnet_prefix', 24), dns=params.get('dns'))
            self.nm.hotspot_down()
            if self.nm.activate_connection(ssid, timeout=ACTIVATE_TIMEOUT_S):
                self._allow_hotspot_autoconnect()
                # owl.py must reread broker_ip/device_id and start
                # heartbeating to the controller (which auto-confirms the
                # reservation on the first message it sees). If the restart
                # fails, the join still worked but no heartbeat will come —
                # surface it so the app doesn't report a clean success.
                warning = None
                try:
                    result = self._system_runner(
                        ['systemctl', 'restart', 'owl.service'])
                    if getattr(result, 'returncode', 0) != 0:
                        warning = 'owl_restart_failed'
                    # The local dashboard reads the broker from CONTROLLER.ini
                    # at start; without this it stayed on the hotspot-era
                    # broker and showed stale state. Only if it is running.
                    self._system_runner(['systemctl', 'try-restart', 'owl-dash.service'])
                except Exception as e:
                    logger.warning("Could not restart owl.service: %s", e)
                    warning = 'owl_restart_failed'
                if warning:
                    logger.warning("owl.service did not restart; the rig "
                                   "will not see a heartbeat until reboot")
                with self._lock:
                    self.wifi_state = 'connected'
                    self.wifi_warning = warning
                    self.wifi_ip = self.nm.get_ip4()
                    # Join committed: the pre-join identity is history, a
                    # later restore_hotspot must not half-revert to it.
                    self.prior_hostname = None
                    self._persist()
                self._clear_join_backup()
                logger.info("Joined rig '%s' as %s (%s)", ssid,
                            params['device_id'], self.wifi_ip)
                return
            error = getattr(self.nm, 'last_error', 'error')
        except Exception as e:
            logger.error("Rig network switch failed: %s", e)
            error = getattr(e, 'kind', 'error')

        self._revert_to_hotspot(ssid, error)

    def _clear_join_backup(self):
        try:
            self._controller_ini_backup.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Could not remove CONTROLLER.ini backup: %s", e)

    def _write_controller_ini(self, params):
        """Point this OWL at the rig: only the seven networked-mode keys.

        Everything else in CONTROLLER.ini (WebDashboard, GPS, Actuation...)
        is preserved untouched.
        """
        # One-time pre-join backup so an abandoned wizard can roll back.
        # A retry must not overwrite it with the already-rig-pointed file.
        backup = self._controller_ini_backup
        if self.controller_ini.exists() and not backup.exists():
            try:
                shutil.copy2(self.controller_ini, backup)
            except OSError as e:
                logger.warning("Could not back up CONTROLLER.ini: %s", e)

        config = configparser.ConfigParser()
        config.read(self.controller_ini)
        for section in ('MQTT', 'Network'):
            if not config.has_section(section):
                config.add_section(section)
        config.set('MQTT', 'enable', 'True')
        config.set('MQTT', 'broker_ip', params['broker_ip'])
        config.set('MQTT', 'broker_port', str(params.get('broker_port', 1883)))
        config.set('MQTT', 'device_id', params['device_id'])
        # The rig's broker login (3.30). A join that brings none clears an
        # old one: it belonged to another rig or to an earlier identity.
        if params.get('broker_password'):
            config.set('MQTT', 'broker_password', params['broker_password'])
        else:
            config.remove_option('MQTT', 'broker_password')
        config.set('Network', 'mode', 'networked')
        config.set('Network', 'static_ip', params['static_ip'])
        config.set('Network', 'controller_ip', params['broker_ip'])

        self._atomic_write_ini(config)
        logger.info("CONTROLLER.ini updated for %s -> broker %s",
                    params['device_id'], params['broker_ip'])

    def _atomic_write_ini(self, config):
        """Write CONTROLLER.ini atomically (tempfile + os.replace).

        This service runs as root, but CONTROLLER.ini is read by the owl
        and owl-dash services running as the install user. mkstemp creates
        the file 0600 root:root, and configparser silently skips files it
        cannot open — which disables MQTT and the token guard on the whole
        device. Always hand the file back to the install user.
        """
        self.controller_ini.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=str(self.controller_ini.parent),
                                        prefix='.controller-', suffix='.ini')
        with os.fdopen(fd, 'w') as handle:
            config.write(handle)
        os.replace(tmp_path, self.controller_ini)
        self._fix_ini_permissions()

    def _fix_ini_permissions(self):
        """chown CONTROLLER.ini to the install user (= config dir owner), 0640."""
        try:
            parent = os.stat(self.controller_ini.parent)
            if hasattr(os, 'chown'):
                os.chown(self.controller_ini, parent.st_uid, parent.st_gid)
            os.chmod(self.controller_ini, 0o640)
        except OSError as e:
            logger.warning(
                "Could not set CONTROLLER.ini ownership/permissions: %s", e)

    def _mint_device_token(self):
        """Mint the per-device token the app presents (X-Device-Token) on
        mutating dashboard routes. Written to CONTROLLER.ini [Security].
        Re-running setup deliberately rotates any existing token.
        """
        token = secrets.token_urlsafe(32)
        config = configparser.ConfigParser()
        config.read(self.controller_ini)
        if not config.has_section('Security'):
            config.add_section('Security')
        config.set('Security', 'device_token', token)
        self._atomic_write_ini(config)
        self.device_token = token
        logger.info("Device token minted into CONTROLLER.ini [Security]")
        return token

    def _revert_to_hotspot(self, ssid, error, delete_profile=True):
        """Failure tail shared by both switch paths: the hotspot must come
        back so the phone can reconnect and read the error."""
        if delete_profile and ssid:
            try:
                self.nm.delete_connection(ssid)
            except Exception as e:
                logger.warning("Could not delete failed connection: %s", e)
        restored = False
        for attempt in range(1, REVERT_HOTSPOT_ATTEMPTS + 1):
            try:
                self.nm.hotspot_up()
                restored = True
                break
            except Exception as e:
                logger.error("Hotspot restore attempt %d/%d failed: %s",
                             attempt, REVERT_HOTSPOT_ATTEMPTS, e)
                if attempt < REVERT_HOTSPOT_ATTEMPTS:
                    time.sleep(2 * attempt)
        with self._lock:
            self.wifi_state = 'failed'
            self.wifi_error = error
            # No AP and no client — the unit is unreachable until the
            # retry timer (or a power cycle) brings the hotspot back.
            self.wifi_warning = None if restored else 'hotspot_unavailable'
            self._persist()
        if restored:
            logger.warning("Join to '%s' failed (%s); hotspot restored",
                           ssid, error)
        else:
            logger.critical("Join to '%s' failed (%s) AND the hotspot did "
                            "not come back; retrying in background",
                            ssid, error)
            self._schedule_hotspot_retry()

    def restore_hotspot(self):
        """Escape hatch: abandon any client connection, re-raise the AP.

        Abandoning a controller join also rolls back the identity that
        _do_switch_controller applied before the radio switch (hostname +
        CONTROLLER.ini), so an abandoned wizard doesn't leave the OWL
        pointed at a rig it never joined.
        """
        with self._lock:
            ssid = self.wifi_ssid
            abandoned_controller = self.wifi_mode == 'controller'
            self.wifi_state = 'idle'
            self.wifi_ssid = None
            self.wifi_ip = None
            self.wifi_error = None
            self.wifi_warning = None
            if abandoned_controller:
                self.wifi_mode = None
                self.join_device_id = None
                self.join_static_ip = None
            self._persist()
        if ssid:
            try:
                self.nm.delete_connection(ssid)
            except Exception as e:
                logger.warning("Could not delete connection '%s': %s", ssid, e)
        if abandoned_controller:
            self._restore_controller_identity()
        self.nm.hotspot_up()

    def _restore_controller_identity(self):
        """Put back the pre-join CONTROLLER.ini and hostname (best-effort)."""
        backup = self._controller_ini_backup
        if backup.exists():
            try:
                os.replace(backup, self.controller_ini)
                self._fix_ini_permissions()
                logger.info("CONTROLLER.ini restored from pre-join backup")
            except OSError as e:
                logger.warning("Could not restore CONTROLLER.ini: %s", e)
        if self.prior_hostname:
            try:
                self.nm.set_hostname(self.prior_hostname, self._system_runner)
                logger.info("Hostname restored to '%s'", self.prior_hostname)
            except Exception as e:
                logger.warning("Could not restore hostname '%s': %s",
                               self.prior_hostname, e)
            self.prior_hostname = None
            self._persist()

    def wifi_result(self):
        with self._lock:
            result = {'state': self.wifi_state, 'mode': self.wifi_mode,
                      'ssid': self.wifi_ssid,
                      'ip': self.wifi_ip, 'error': self.wifi_error,
                      'warning': self.wifi_warning}
            if self.wifi_mode == 'controller':
                result['device_id'] = self.join_device_id
                result['static_ip'] = self.join_static_ip
            return result

    def camera_diagnostics(self):
        """Module-level camera_diagnostics with this instance's runner
        (tests inject a fake system_runner)."""
        return camera_diagnostics(self._system_runner)

    # ------------------------------------------------------------------
    # Cloud provisioning (Noktura bridge credential from the app)
    # ------------------------------------------------------------------
    def cloud_status(self):
        """What the app sees in /setup/api/info: None until provisioned.

        Read from CONTROLLER.ini [Cloud], the source of truth: the persisted
        state file survives re-arming and used to report a site the unit had
        since left. provisioned_at comes from this setup run when it
        provisioned the same site."""
        cloud = cloud_provision.read_cloud_config(self.controller_ini)
        if not cloud['enabled'] or not cloud['device_id']:
            return None
        provisioned_at = None
        if self.cloud and self.cloud.get('device_id') == cloud['device_id']:
            provisioned_at = self.cloud.get('provisioned_at')
        return {'device_id': cloud['device_id'], 'portal_url': cloud['portal_url'],
                'provisioned_at': provisioned_at}

    def provision_cloud(self, data):
        """Hand the bridge credential from the app to the root helper
        (utils.cloud_provision). Raises ValueError (bad payload -> 400) or
        CloudProvisionError (helper missing or failed -> 500). The result
        is persisted so /setup/api/info shows it after a reboot.
        CloudSiteConflict (-> 409) when the unit is connected to another site
        and the app did not ask to replace it."""
        cloud_provision.refuse_networked_owl(self.controller_ini)
        self.cloud = cloud_provision.provision(self._cloud_runner, data,
                                               controller_ini=self.controller_ini)
        self._persist()
        return self.cloud_status()

    # ------------------------------------------------------------------
    # Finish + teardown
    # ------------------------------------------------------------------
    def finish(self, mode, new_password=None):
        """Complete setup. Raises ValueError on a bad request.

        standalone: apply the user's permanent hotspot password.
        wifi:       only valid once the join actually succeeded.
        controller: like wifi, but requires a controller-mode join.

        Returns the freshly minted device token (all modes) so the finish
        response can hand it to the app — the only time it is shown.
        """
        if mode == 'standalone':
            if not new_password or len(new_password) < 8:
                raise ValueError('A new hotspot password of at least 8 characters '
                                 'is required to finish standalone setup')
            # Mint before the delayed re-key so the token rides the finish
            # response (the AP restart drops the phone moments later).
            token = self._mint_device_token()
            # Re-keying the hotspot restarts the AP and drops the phone, so
            # the finish response must reach it first — same delayed-switch
            # trick as request_join. Teardown runs after the re-key.
            timer = self._timer_factory(
                SWITCH_DELAY_S, lambda: self._finish_standalone(new_password))
            timer.daemon = True
            timer.start()
            return token
        elif mode == 'wifi':
            if self.wifi_state != 'connected':
                raise ValueError('Cannot finish: the OWL has not joined a WiFi '
                                 'network yet')
        elif mode == 'controller':
            if self.wifi_state != 'connected' or self.wifi_mode != 'controller':
                raise ValueError('Cannot finish: the OWL has not joined the '
                                 'rig network yet')
        else:
            raise ValueError(f"Unknown mode '{mode}'")

        token = self._mint_device_token()
        self.state = 'done'
        self._persist()
        self._teardown()
        return token

    def _finish_standalone(self, new_password):
        """Deferred tail of finish(standalone): re-key the hotspot, then
        tear down. The phone rejoins with the new password."""
        if self.nm.is_supported():
            applied = False
            for attempt in range(1, REVERT_HOTSPOT_ATTEMPTS + 1):
                try:
                    self.nm.set_hotspot_password(new_password)
                    applied = True
                    break
                except Exception as e:
                    logger.error("Hotspot re-key attempt %d/%d failed: %s",
                                 attempt, REVERT_HOTSPOT_ATTEMPTS, e)
                    if attempt < REVERT_HOTSPOT_ATTEMPTS:
                        time.sleep(2 * attempt)
            if not applied:
                # Stay armed: the setup password still works and the phone
                # can retry finish rather than being locked out.
                logger.critical("Could not apply the permanent hotspot "
                                "password; setup stays armed")
                return
        self.state = 'done'
        self._persist()
        self._teardown()

    def _teardown(self):
        """Remove all first-boot surface, then exit cleanly.

        systemd's ConditionPathExists on the flag prevents a restart.
        The exit is delayed so the finish HTTP response flushes first.
        """
        try:
            self.flag_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            # Still armed: exit non-zero so systemd sees a failure and the
            # next start tries the teardown again
            logger.error("Could not remove first-boot flag: %s", e)
            self._exit_code = 1
        # The flag is on FAT32: an unsynced unlink can come back after a
        # power cut and re-run setup on a finished unit
        try:
            os.sync()
        except (AttributeError, OSError):
            pass
        try:
            self.state_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Could not remove first-boot state: %s", e)

        avahi_file = Path(AVAHI_SERVICE_FILE)
        try:
            avahi_file.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning("Could not remove avahi service file: %s", e)

        try:
            self._system_runner(['ufw', 'delete', 'allow', f'{SETUP_PORT}/tcp'])
        except Exception as e:
            logger.warning("Could not remove ufw rule: %s", e)

        logger.info("First-boot setup complete; exiting")
        timer = self._timer_factory(EXIT_DELAY_S, self._exit_fn)
        timer.daemon = True
        timer.start()
