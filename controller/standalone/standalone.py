#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
OWL Dashboard Server
-------------------
Standalone web dashboard for the OpenWeedLocator (OWL) providing a WiFi-accessible interface
for monitoring and control using MQTT for inter-process communication.
"""

import os
import sys
import glob
import shutil
import socket
import threading
import time
import logging
import subprocess
import configparser
import uuid
from pathlib import Path
from datetime import datetime
import urllib.request
import urllib.error

sys.path.append(os.path.join(os.path.dirname(__file__), '..', '..'))
from utils.mqtt_manager import DashMQTTSubscriber, transfer_covers, GPS_PUSH_SOURCES
from utils.session_metadata import (clean_session_metadata, COLLECT_CAPTURE_DEFAULTS, COLLECT_LANGUAGES,
                                    OWL_CAPTURE_DEFAULTS, capture_settings_from, coerce_capture_value,
                                    ini_value, last_pick_values, load_last_pick, merge_session_file,
                                    presets_from_config, read_session_file,
                                    add_custom_crop, remove_custom_crop, CUSTOM_CROPS_KEY)
from utils.actuation import ActuationCalculator, GEOMETRY_LIMITS, clamp_geometry
from utils.shared_types import parse_switch
from utils.paths import home_dir
from utils.input_manager import get_rpi_version
from utils.device_identity import get_device_serial, read_identity
from utils import software_update
from utils import support_bundle
from utils import cloud_provision
from utils import unit_policy
from utils.ai_capability import algorithm_refusal
from utils.detection_map import MapStore, read_layout
from utils.map_routes import create_map_blueprint
from utils.directory_manager import (scan_sessions, stream_zip, is_session_id,
                                     read_session_locations,
                                     scan_exif_locations, read_session_tracks)
from utils.config_manager import (
    build_config_filename, parse_config_meta, strip_geometry_keys, GEOMETRY_FILE,
    stamp_config_meta, atomic_write_config, AUTOSAVE_CONFIG, seed_autosave,
    strip_legacy_min_area, config_unsaved_state, ConfigValidator, write_ini_section,
    config_profile_path, strip_unit_settings, save_actuation, reset_actuation, ACTUATION_DEFAULTS,
)
from utils.lut_manager import LUTProfileManager, LUTProfileError, MIN_CLASS_PIXELS
from utils.painter_sessions import (
    PainterSessionStore, PainterError, validate_strokes,
    collect_class_pixels, preview_images, make_thumbnail_jpeg,
)
from utils.network_manager import NetworkManager
from controller.standalone.network_settings import NetworkSettingsManager
from controller.standalone.settings_routes import (
    make_token_reader, check_device_token, create_settings_blueprint,
    ensure_device_token, ssh_enabled,
)
try:
    from version import APP_CONTRACT_VERSION
except Exception:
    APP_CONTRACT_VERSION = 1

# GreenOnBrown keys carrying float values; every other key on the
# /api/config/param route is an integer threshold.
FLOAT_CONFIG_PARAMS = {'min_detection_area_percent'}

# How long /api/algorithm/set waits for the OWL to report the new detector
# running before giving up on saving it. Loading ultralytics on a Pi 4 can
# take tens of seconds.
ALGORITHM_CONFIRM_TIMEOUT_S = 180
ALGORITHM_CONFIRM_POLL_S = 1.0

USB_ROOT = '/media'

# nginx in front of this dashboard (controller/shared/setup.sh). Its upload
# limit decides whether a model upload ever reaches /api/models/upload: a
# unit set up before 3.29 still has nginx's 1 MB default until
# tools/model_support_setup.sh runs.
NGINX_SITE = '/etc/nginx/sites-available/owl-dash'
_upload_limit_cache = {}


def nginx_upload_limit_mb(site=NGINX_SITE):
    """The client_max_body_size nginx enforces, in MB (1 when unset, nginx's
    default), or None when there is no nginx site (a laptop, a test)."""
    try:
        stamp = os.stat(site).st_mtime_ns
    except OSError:
        return None
    if _upload_limit_cache.get('stamp') != stamp:
        limit = 1.0
        try:
            with open(site, encoding='utf-8', errors='replace') as f:
                for line in f:
                    words = line.split('#', 1)[0].replace(';', ' ').split()
                    if len(words) >= 2 and words[0] == 'client_max_body_size':
                        value, unit = words[1].lower(), 1.0
                        if value[-1:] in ('k', 'm', 'g'):
                            unit = {'k': 1 / 1024, 'm': 1.0, 'g': 1024.0}[value[-1]]
                            value = value[:-1]
                        else:
                            unit = 1 / (1024 * 1024)
                        limit = 0.0 if value == '0' else float(value) * unit
                        break
        except (OSError, ValueError):
            limit = None
        _upload_limit_cache.update(stamp=stamp, limit=limit)
    return _upload_limit_cache['limit']


def usb_path(path):
    """Real path of `path` if it lies inside /media (USB drives), else None.

    A prefix check alone lets '/media/../home/owl/owl/config/CONTROLLER.ini'
    (the device token) through, and a symlink on a USB stick would point
    anywhere. Resolve first, then compare.
    """
    if not isinstance(path, str) or not path or '\x00' in path:
        return None
    root = os.path.realpath(USB_ROOT)
    real = os.path.realpath(path)
    try:
        if os.path.commonpath([root, real]) != root:
            return None
    except ValueError:  # different drives (Windows dev machines)
        return None
    return real

try:
    from flask import Flask, Response, render_template, request, jsonify, send_from_directory, send_file
    import psutil
    import cv2
    import numpy as np
except ImportError as e:
    print(f"Error: Required modules not installed. Error: {e}")
    sys.exit(1)


class OWLDashboard:
    def __init__(self):
        self.config = None

        self.controller_type = None

        self.latest_frame = None
        self.frame_lock = threading.Lock()
        self.frame_interval = 0.1
        self.last_yield_time = 0
        self.disconnect_threshold = 2.0  # seconds without new frame => disconnected placeholder

        self.fan_state = 'auto'
        # Latest /api/algorithm/set request still waiting to be saved
        self._algorithm_request = None

        self.logger = logging.getLogger(__name__)
        self.load_config()
        self.setup_logging()

        # Probe-once tool paths. The stats endpoint polls every 2 s, so a
        # missing binary (OS Lite ships without usbutils) must warn once at
        # startup, never per poll.
        self.lsusb_path = shutil.which('lsusb')
        if self.lsusb_path is None:
            self.logger.warning("lsusb not found; USB device listing disabled (install usbutils)")
        self.vcgencmd_path = shutil.which('vcgencmd')
        if self.vcgencmd_path is None:
            self.logger.warning("vcgencmd not found; CPU temperature unavailable")
        self.rpi_version = get_rpi_version()

        # One writer at a time for the INI files (see _persist_config_change)
        self._config_write_lock = threading.RLock()
        self.app = Flask(__name__,
                         static_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static'),
                         template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates'))

        # A factory OWL joined to a rig by the phone app keeps this dashboard,
        # but owl.py now talks to the rig's broker on owl/<id>/ topics.
        # Following CONTROLLER.ini keeps the dashboard in step with it.
        networked = self.config.get('Network', 'mode', fallback='standalone') == 'networked'
        self.mqtt_client = DashMQTTSubscriber(
            broker_host=self.config.get('MQTT', 'broker_ip', fallback='localhost') if networked else 'localhost',
            broker_port=self.config.getint('MQTT', 'broker_port', fallback=1883) if networked else 1883,
            client_id=f'owl_dashboard_{os.getpid()}',
            device_id=self.config.get('MQTT', 'device_id', fallback=None) if networked else None,
            cloud_device_id=self.cloud_device_id if self.cloud_enable else None,
            broker_password=self.config.get('MQTT', 'broker_password', fallback='').strip() if networked else None)

        try:
            self.mqtt_client.start()
            self.logger.info("Connected to MQTT broker")
        except Exception as e:
            self.logger.error(f"Failed to connect to MQTT: {e}")
            self.mqtt_client = None

        # Weed painter: in-memory painting sessions + LUT profile storage.
        # Standalone runs on the same Pi as owl.py, so profiles are written
        # straight to the directory the detection loop reads from.
        self.painter_store = PainterSessionStore()
        repo_root = str(home_dir())
        self.lut_profile_manager = LUTProfileManager(
            os.path.abspath(os.path.join(repo_root, 'config', 'lut_profiles')))
        self.lut_profile_manager.ensure_builtin_profiles()

        # Device settings: in-place network reconfig, passwords, power.
        # Mutating routes are guarded by CONTROLLER.ini [Security]
        # device_token (minted at provisioning). A settings file with no
        # token gets one here, so the guard is on for every unit; with no
        # readable token the routes answer 403. nmcli runs through sudo -n,
        # permitted by the 95-owl-device-settings sudoers file from
        # controller/shared/setup.sh.
        self.controller_ini_path = str(
            home_dir('config', 'CONTROLLER.ini'))
        ensure_device_token(self.controller_ini_path)
        self.token_reader = make_token_reader(self.controller_ini_path)
        nm = NetworkManager(runner=self._sudo_runner)
        self.network_settings = NetworkSettingsManager(nm)
        # A phone-hotspot session that died with the process must not leave
        # its throwaway profile behind (NetworkManager could pick it later)
        if NetworkManager.is_supported():
            self.network_settings.cleanup_stale_temporary()
            # A join still waiting to be confirmed when this process stopped
            self.network_settings.resume_pending_confirm()
            # Hotspots made by an older setup.sh offer WPA3 that phones can't
            # join; fixed in place, live from the next time the hotspot comes up
            try:
                nm.ensure_hotspot_radio_settings()
            except Exception as e:
                self.logger.warning(f"Could not update hotspot radio settings: {e}")
            # A factory unit is 2.4 GHz only: networks saved before 3.30 are
            # pinned to that band (nothing happens on a self-built OWL)
            try:
                nm.pin_client_profiles_to_24ghz()
            except Exception as e:
                self.logger.warning(f"Could not pin Wi-Fi profiles to 2.4 GHz: {e}")
        # Software version for the app's Maintenance card (system_stats).
        # Computed once: the dashboard restarts after an update.
        self.version_info = self._read_version_info()

        self.setup_routes()

        # The AI assistant and the widgets it makes are off unless the owner
        # switched them on in CONTROLLER.ini ([Agent] enable = True), and never
        # on a factory unit (utils/unit_policy.py). Off means not built: the
        # routes answer 404 and the page loads none of the assistant's script.
        self.widget_manager = None
        self.agent_engine = None
        self.agent_enabled = unit_policy.agent_enabled(self.config)
        if self.agent_enabled:
            self.start_agent()

        self.logger.info("OWL Dashboard initialized")

    def start_agent(self):
        """Build the widget system and the agent engine. A failure here never
        blocks the dashboard."""
        widgets_dir = str(home_dir('agent', 'widgets'))
        try:
            from agent.widget_manager import WidgetManager
            self.widget_manager = WidgetManager(widgets_dir)
        except Exception as e:
            self.logger.warning(f"Widget system unavailable: {e}")
            self.widget_manager = None

        try:
            from agent import ToolRegistry, AgentEngine
            registry = ToolRegistry(developer_mode=False)
            registry.discover()
            agent_context = {
                'mqtt_client': self.mqtt_client,
                'config': self.config,
                'widget_manager': self.widget_manager,
            }
            sessions_dir = str(home_dir('agent', 'sessions'))
            self.agent_engine = AgentEngine(
                tool_registry=registry,
                context=agent_context,
                sessions_dir=sessions_dir,
            )
        except Exception as e:
            self.logger.warning(f"Agent engine unavailable: {e}")
            self.agent_engine = None

    def get_owl_service_state(self):
        """Return the true systemd state of owl.service."""
        try:
            result = self._run_systemctl_command(["is-active", "owl.service"])
            is_active = result.stdout.strip() == "active"
            return {"active": is_active, "status": result.stdout.strip()}
        except Exception as e:
            self.logger.warning(f"Could not get owl.service state: {e}")
            return {"active": False, "status": "unknown"}

    def control_owl_service(self, action):
        """Start or stop the owl.service, returning a detailed result."""
        if action not in ("start", "stop"):
            return False, "Invalid action specified"
        try:
            self.logger.info(f"Attempting to run systemctl action: '{action}'")

            if action == "start":
                # Clear any failed state first (idempotent, harmless if not failed)
                self._run_systemctl_command(["reset-failed", "owl.service"], needs_sudo=True)

            result = self._run_systemctl_command([action, "owl.service"], needs_sudo=True)

            self.logger.info(f"systemctl command finished with return code: {result.returncode}")
            if result.stdout:
                self.logger.info(f"systemctl stdout: {result.stdout.strip()}")
            if result.stderr:
                self.logger.error(f"systemctl stderr: {result.stderr.strip()}")

            if result.returncode == 0:
                return True, f"OWL service '{action}' command issued successfully."
            else:
                error_message = result.stderr.strip() or f"Failed to {action} owl.service."
                return False, error_message
        except Exception as e:
            self.logger.error(f"An unexpected Python error occurred in control_owl_service: {e}", exc_info=True)
            return False, f"An unexpected error occurred: {str(e)}"

    def _device_protected_pins(self):
        """BOARD pins this OWL's own GPS hardware uses, from CONTROLLER.ini as it
        is now (owl.py reads [GPS] from the same file, so both agree)."""
        cfg = configparser.ConfigParser()
        cfg.read(home_dir('config', 'CONTROLLER.ini'))
        return ConfigValidator.protected_pins(cfg)

    def load_config(self):
        """Load CONTROLLER.ini for dashboard settings.

        Detection parameters (thresholds, algorithm, etc.) come from owl.py
        via MQTT — not from config files. The dashboard only needs its own
        infrastructure config (MQTT broker, port, GPS source).
        """
        self.config = configparser.ConfigParser()

        controller_ini = home_dir('config', 'CONTROLLER.ini')
        if controller_ini.exists():
            # configparser silently skips unreadable files — a root-owned
            # CONTROLLER.ini (past provisioning bug) would quietly drop the
            # broker/token/network settings, so check what was actually read.
            read_ok = self.config.read(controller_ini)
            if read_ok:
                self.logger.info(f"Config loaded from {controller_ini}")
            else:
                self.logger.error(
                    f"CONTROLLER.ini exists but could not be read (check "
                    f"ownership/permissions: ls -l {controller_ini}) - broker, "
                    f"token and network settings will use defaults")
        else:
            self.logger.warning(f"CONTROLLER.ini not found at {controller_ini}")

        # Cloud (Noktura) link config — used for the connectivity indicator.
        # Absent/disabled on un-provisioned devices (the common case).
        self.cloud_enable = self.config.getboolean('Cloud', 'enable', fallback=False)
        self.cloud_device_id = self.config.get('Cloud', 'device_id', fallback='').strip()
        self.cloud_portal_url = self.config.get('Cloud', 'portal_url', fallback='').strip().rstrip('/')

        # controller_type is read on-demand via _get_controller_type()
        self.controller_type = 'none'

    def setup_logging(self):
        """Setup logging"""
        # Was Path('../../logs'): relative to wherever the dashboard was
        # started from, so anything but controller/standalone/ wrote elsewhere
        log_dir = home_dir('logs')
        log_dir.mkdir(parents=True, exist_ok=True)

        log_file = log_dir / f"owl_dashboard_{datetime.now().strftime('%Y%m%d')}.log"
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler(log_file),
                logging.StreamHandler()
            ]
        )
        self.logger = logging.getLogger("OWL.Dashboard")

    def get_usb_storage_info(self):
        devices = []
        try:
            df_command = None
            for path in ['/bin/df', '/usr/bin/df']:
                if os.path.exists(path):
                    df_command = path
                    break

            if not df_command:
                self.logger.error("df command not found")
                return devices

            result = subprocess.run([df_command, '-h'],
                                    capture_output=True, text=True, timeout=10)

            if result.returncode != 0:
                self.logger.error(f"df command failed: {result.stderr}")
                return devices

            for line in result.stdout.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 6:
                    device = parts[0]
                    mount_point = parts[5]

                    # Check if it's a USB device (starts with /dev/ and mounted in /media/)
                    if device.startswith('/dev/') and '/media/' in mount_point:
                        devices.append({
                            'device': device,
                            'size': parts[1],
                            'used': parts[2],
                            'available': parts[3],
                            'mount_point': mount_point
                        })
                        self.logger.info(f"Found USB device: {device} mounted at {mount_point}")

        except Exception as e:
            self.logger.error(f"Error retrieving USB storage info: {e}")

        return devices

    def browse_files(self, directory):
        """Browse files in a directory with directory support"""
        files = []
        try:
            directory_path = Path(directory)
            if not directory_path.exists() or not directory_path.is_dir():
                self.logger.warning(f"Directory does not exist or is not a directory: {directory}")
                return files

            # Security check - only allow browsing under /media
            if not str(directory_path).startswith('/media'):
                self.logger.warning(f"Directory access denied: {directory}")
                return files

            for entry in directory_path.iterdir():
                try:
                    stat = entry.stat()
                    files.append({
                        'name': entry.name,
                        'path': str(entry),
                        'size': stat.st_size,
                        'is_directory': entry.is_dir(),
                        'modified': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
                        'size_formatted': self.format_file_size(stat.st_size) if not entry.is_dir() else 'Directory'
                    })
                except Exception as e:
                    self.logger.warning(f"Error reading {entry}: {e}")
                    continue

            # Sort: directories first, then by name
            files.sort(key=lambda x: (not x['is_directory'], x['name'].lower()))

            self.logger.info(f"Found {len(files)} items in {directory}")

        except Exception as e:
            self.logger.error(f"Error browsing {directory}: {e}")

        return files

    def format_file_size(self, size_bytes):
        """Format file size in human readable format"""
        if size_bytes == 0:
            return "0 B"
        size_names = ["B", "KB", "MB", "GB", "TB"]
        i = 0
        while size_bytes >= 1024.0 and i < len(size_names) - 1:
            size_bytes /= 1024.0
            i += 1
        return f"{size_bytes:.1f} {size_names[i]}"

    def setup_routes(self):
        """Setup Flask routes with MQTT"""

        @self.app.route('/')
        def index():
            """Main dashboard page"""
            return render_template('index.html', agent_enabled=getattr(self, 'agent_enabled', False),
                                   agent_note=unit_policy.agent_off_note())

        @self.app.before_request
        def agent_switch():
            """The assistant's routes do not exist where it is off."""
            if not getattr(self, 'agent_enabled', False) and unit_policy.is_agent_route(request.path):
                return jsonify({'success': False, 'error': 'not_found'}), 404

        @self.app.route('/api/owl/start', methods=['POST'])
        def start_owl():
            """Starts the owl.service using the robust control method."""
            ok, message = self.control_owl_service('start')
            if ok:
                return jsonify({'success': True, 'message': message})
            else:
                return jsonify({'success': False, 'error': message}), 500

        @self.app.route('/api/network/reset-setup', methods=['POST'])
        def reset_network_setup():
            """Re-arm first-boot setup mode (controller/setup/).

            Runs the root-owned helper that install_firstboot.sh placed in
            /usr/local/sbin (sudoers points only at that immutable path —
            never at repo files the dashboard user can edit). The helper
            just touches the first-boot flag; the setup service restores
            the rest itself at startup.

            Token-guarded: re-arming puts the hotspot back on this unit's
            setup password on the next boot.
            """
            denied = self._check_device_token()
            if denied is not None:
                return denied
            helper = '/usr/local/sbin/owl-firstboot-arm'
            if not os.path.exists(helper):
                return jsonify({'success': False,
                                'error': 'First-boot setup is not installed '
                                         'on this unit'}), 404
            try:
                result = subprocess.run(
                    ['/usr/bin/sudo', '-n', helper],
                    capture_output=True, text=True, timeout=15)
            except Exception as e:
                self.logger.error(f"Reset network setup failed: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500
            if result.returncode != 0:
                error = result.stderr.strip() or 'Re-arm helper failed'
                self.logger.error(f"Reset network setup failed: {error}")
                return jsonify({'success': False, 'error': error}), 500
            return jsonify({'success': True,
                            'message': 'Setup mode armed. Reboot the OWL to '
                                       'enter first-boot setup.'})

        @self.app.route('/api/owl/stop', methods=['POST'])
        def stop_owl():
            """Stops the owl.service using the robust control method."""
            ok, message = self.control_owl_service('stop')
            if ok:
                return jsonify({'success': True, 'message': message})
            else:
                return jsonify({'success': False, 'error': message}), 500

        @self.app.route('/api/owl/restart', methods=['POST'])
        def restart_owl():
            """Restart owl.service (token-guarded; used by the app after a
            restart-required config change like resolution).

            Fire-and-forget: `systemctl restart` blocks until the unit is
            down and back up, which outlives the 5 s command timeout and
            produced false 500s for restarts that were actually proceeding.
            """
            denied = self._check_device_token()
            if denied is not None:
                return denied
            systemctl = shutil.which('systemctl') or '/usr/bin/systemctl'
            try:
                subprocess.Popen(['sudo', systemctl, 'restart', 'owl.service'],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            except Exception as e:
                self.logger.error(f"owl.service restart failed to launch: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500
            self.logger.info("owl.service restart requested")
            return jsonify({'success': True,
                            'message': 'OWL service restarting.'})

        @self.app.route('/api/camera/calibrate-awb', methods=['POST'])
        def calibrate_awb():
            """One-tap white balance: OWL samples auto AWB for ~2 s and locks
            the result as manual gains (mqtt_manager calibrate_awb). Progress
            and the resulting gains arrive via state['awb_calibration'],
            surfaced in /api/system_stats.

            Deliberately NOT token-guarded: the kiosk browser sends no
            X-Device-Token (there is no localhost bypass), and this is the
            same privilege class as /api/config/section, which already
            lets the kiosk set awb_mode/gains directly."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                result = self.mqtt_client._send_command('calibrate_awb')
                if isinstance(result, dict) and not result.get('success', True):
                    return jsonify(result), 500
                return jsonify({'success': True,
                                'message': 'Calibrating white balance. Hold the '
                                           'white card still for a few seconds.'})
            except Exception as e:
                self.logger.error(f"Error starting white balance calibration: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/time/sync', methods=['POST'])
        def sync_time():
            """Set the OWL clock from the phone (token-guarded).

            CM5/Pi units have no RTC: powered off, the clock freezes and comes
            back stale, corrupting session names, log timestamps and EXIF
            capture times whenever there is no internet for NTP. The app posts
            its epoch on connect; drift beyond 10 s steps the clock via the
            passwordless-sudo date rule from setup.sh. A live NTP sync is more
            accurate than phone time and always wins.
            """
            denied = self._check_device_token()
            if denied is not None:
                return denied
            data = request.get_json(silent=True) or {}
            try:
                phone_epoch = float(data.get('epoch_ms')) / 1000.0
            except (TypeError, ValueError):
                return jsonify({'success': False,
                                'error': 'epoch_ms (unix ms, number) required'}), 400
            # Sanity window (2025..2100): a garbage value must never hurl the
            # clock decades away.
            if not 1735689600 < phone_epoch < 4102444800:
                return jsonify({'success': False,
                                'error': 'epoch_ms out of plausible range'}), 400

            drift = phone_epoch - time.time()
            result = {'success': True, 'drift_seconds': round(drift, 1),
                      'adjusted': False, 'timezone_set': False,
                      'ntp_synced': False}

            if self._ntp_synchronized():
                # NTP is live — the system clock is already right; report the
                # (phone's) drift but leave the clock alone.
                result['ntp_synced'] = True
            elif abs(drift) >= 10:
                date_bin = shutil.which('date') or '/usr/bin/date'
                try:
                    proc = subprocess.run(
                        ['sudo', '-n', date_bin, '-u', '-s', f'@{phone_epoch:.3f}'],
                        capture_output=True, text=True, timeout=10)
                except Exception as e:
                    return jsonify({'success': False, 'error': str(e)}), 500
                if proc.returncode != 0:
                    self.logger.warning(
                        f"Time sync refused: {proc.stderr.strip() or 'sudo denied'}")
                    return jsonify({
                        'success': False,
                        'error': 'Clock set not permitted on this unit '
                                 '(re-run setup.sh to install the sudo rule)'}), 503
                result['adjusted'] = True
                self.logger.info(f"Clock set from app: drift was {drift:+.1f} s")

            # Timezone (optional): affects local timestamps + EXIF OffsetTime.
            # Validated against the system zoneinfo database, never shell-interpolated.
            tz = (data.get('timezone') or '').strip()
            if tz and '..' not in tz and os.path.isfile(os.path.join('/usr/share/zoneinfo', tz)):
                if tz != self._current_timezone():
                    tdc_bin = shutil.which('timedatectl') or '/usr/bin/timedatectl'
                    try:
                        proc = subprocess.run(['sudo', '-n', tdc_bin, 'set-timezone', tz],
                                              capture_output=True, text=True, timeout=10)
                        if proc.returncode == 0:
                            result['timezone_set'] = True
                            self.logger.info(f"Timezone set from app: {tz}")
                        else:
                            self.logger.warning(
                                f"Timezone set refused: {proc.stderr.strip() or 'sudo denied'}")
                    except Exception as e:
                        self.logger.warning(f"Timezone set failed: {e}")

            return jsonify(result)

        def _hardware_locked_response(feature):
            reason = (f'{self._get_controller_type().upper()} controller '
                      f'active - use physical switches')
            # 'error' is what api clients (phone app) surface; 'message'
            # kept for older kiosk JS that reads it.
            return jsonify({'success': False, 'error': reason,
                            'message': reason}), 423

        def _command_response(result, success_log):
            """_send_command reports failure by RETURNING {'success': False}
            — it never raises — so an unchecked jsonify(result) sent HTTP
            200 for commands that were never delivered."""
            if isinstance(result, dict) and not result.get('success', True):
                self.logger.error(
                    f"{success_log} FAILED: {result.get('error', 'unknown')}")
                return jsonify(result), 503
            self.logger.info(success_log)
            return jsonify(result)

        # Spraying is never refused here for a hardware switch: the OWL
        # decides (a switch OFF wins, ON lets the dashboard choose spot,
        # blanket or off) and its spray state says why when it refuses.
        @self.app.route('/api/detection/start', methods=['POST'])
        def start_detection():
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_detection_enable(True)
            return _command_response(result, "Detection enabled via dashboard")

        @self.app.route('/api/detection/stop', methods=['POST'])
        def stop_detection():
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_detection_enable(False)
            return _command_response(result, "Detection disabled via dashboard")

        @self.app.route('/api/map-only', methods=['POST'])
        def set_map_only():
            """Map only: {on: true|false}. Detection runs for the map with
            every output off. The OWL refuses it while the cab switch is on
            (state 'spray' -> 'refusal' says why)."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                on = parse_switch((request.get_json(silent=True) or {}).get('on'))
            except ValueError as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            result = self.mqtt_client.set_map_only(on)
            return _command_response(result, f"Map only {'on' if on else 'off'} via dashboard")

        @self.app.route('/api/recording/start', methods=['POST'])
        def start_recording():
            if self._is_hardware_locked('recording'):
                return _hardware_locked_response('recording')

            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_image_sample_enable(True)
            return _command_response(result, "Recording enabled via dashboard")

        @self.app.route('/api/recording/stop', methods=['POST'])
        def stop_recording():
            if self._is_hardware_locked('recording'):
                return _hardware_locked_response('recording')

            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_image_sample_enable(False)
            return _command_response(result, "Recording disabled via dashboard")

        @self.app.route('/api/nozzles/all-on', methods=['POST'])
        def nozzles_all_on():
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_detection_mode(2)
            return _command_response(
                result, "All outputs on via dashboard")

        @self.app.route('/api/nozzles/all-off', methods=['POST'])
        def nozzles_all_off():
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            result = self.mqtt_client.set_detection_mode(1)
            return _command_response(result, "All outputs off via dashboard")

        @self.app.route('/api/nozzles/hold', methods=['POST'])
        def nozzles_hold():
            """Hold to spray: {ms} lease, renewed about every second while the
            button is held; 0 releases. The OWL turns every nozzle off by
            itself at most 1.5 s after the last renew, so a phone that leaves
            mid-hold cannot leave them on. No time limit while held. Works
            with the switch off; refused during first-boot or an
            on_error = off fault."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            data = request.get_json(silent=True) or {}
            try:
                ms = int(data.get('ms', 0))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'ms must be a number'}), 400
            result = self.mqtt_client.hold_spray(ms)
            return _command_response(result, f"Hold outputs on ({ms} ms) via dashboard")

        @self.app.route('/api/nozzles/test', methods=['POST'])
        def nozzles_test():
            """Nozzle test: {relays: [0-based], duration_ms}. An empty list
            stops it. The OWL switches the nozzles off itself when the time
            runs out (at most 10 s) and refuses while spraying."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            data = request.get_json(silent=True) or {}
            relays = data.get('relays') or []
            if not isinstance(relays, list) or not all(
                    isinstance(r, int) and not isinstance(r, bool) for r in relays):
                return jsonify({'success': False, 'error': 'relays must be a list of output numbers'}), 400
            try:
                duration_ms = int(data.get('duration_ms', 10000))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'duration_ms must be a number'}), 400
            result = self.mqtt_client._send_command(
                'test_nozzles', value={'relays': relays, 'duration_ms': duration_ms})
            return _command_response(result, f"Output test {relays} via dashboard")

        @self.app.route('/api/tracking/set', methods=['POST'])
        def set_tracking():
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                try:
                    value = parse_switch(data.get('value'))
                except ValueError as e:
                    return jsonify({'success': False, 'error': str(e)}), 400
                result = self.mqtt_client._send_command('set_tracking', value=value)
                self._persist_config_change('Tracking', 'tracking_enabled', str(value))
                self.logger.info(f"Tracking {'enabled' if value else 'disabled'} via dashboard")
                if not result.get('success'):
                    # Saved for the next start, but the running OWL did not get it
                    return jsonify(result), 503
                return jsonify({'success': True, 'tracking_enabled': value})
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/sensitivity/set', methods=['POST'])
        def set_sensitivity():
            """Set sensitivity to specific level"""
            if self._is_hardware_locked('sensitivity'):
                return jsonify({
                    'success': False,
                    'message': f'{self._get_controller_type().upper()} controller active - use physical switches'
                }), 423

            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500

            try:
                data = request.get_json() or {}
                level = data.get('level', '').lower()

                if not level:
                    return jsonify({'success': False, 'error': 'Level parameter required'}), 400

                result = self.mqtt_client.set_sensitivity_level(level)

                if result.get('success'):
                    self.logger.info(f"Sensitivity set to {level} via dashboard")
                    return jsonify({'success': True, 'message': f'Sensitivity set to {level}'})
                else:
                    return jsonify({'success': False, 'error': result.get('error', 'Unknown error')}), 500

            except Exception as e:
                self.logger.error(f"Error setting sensitivity: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/sensitivity/presets', methods=['GET'])
        def get_sensitivity_presets():
            """Get available sensitivity presets from OWL state."""
            try:
                if not self.mqtt_client:
                    return jsonify({'success': False, 'error': 'MQTT not connected'}), 500

                state = self.mqtt_client.get_state()
                presets = state.get('sensitivity_presets', [])
                active = state.get('sensitivity_level', 'medium')

                return jsonify({
                    'success': True,
                    'presets': presets,
                    'active': active
                })
            except Exception as e:
                self.logger.error(f"Error getting sensitivity presets: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/sensitivity/save', methods=['POST'])
        def save_sensitivity_preset():
            """Save current slider values as a custom preset."""
            try:
                if not self.mqtt_client:
                    return jsonify({'success': False, 'error': 'MQTT not connected'}), 500

                data = request.get_json() or {}
                name = data.get('name', '').strip()
                if not name:
                    return jsonify({'success': False, 'error': 'Preset name required'}), 400

                result = self.mqtt_client._send_command('save_sensitivity_preset', name=name)
                return jsonify(result)

            except Exception as e:
                self.logger.error(f"Error saving sensitivity preset: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/sensitivity/delete', methods=['POST'])
        def delete_sensitivity_preset():
            """Delete a custom sensitivity preset."""
            try:
                if not self.mqtt_client:
                    return jsonify({'success': False, 'error': 'MQTT not connected'}), 500

                data = request.get_json() or {}
                name = data.get('name', '').strip()
                if not name:
                    return jsonify({'success': False, 'error': 'Preset name required'}), 400

                result = self.mqtt_client._send_command('delete_sensitivity_preset', name=name)
                return jsonify(result)

            except Exception as e:
                self.logger.error(f"Error deleting sensitivity preset: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        # ==================== Weed painter ====================

        @self.app.route('/api/painter/session', methods=['POST'])
        def painter_session_start():
            """Start a painting session (frozen frames held server-side)."""
            return jsonify({'success': True,
                            'session_id': self.painter_store.new_session()})

        @self.app.route('/api/painter/session/end', methods=['POST'])
        def painter_session_end():
            data = request.get_json() or {}
            self.painter_store.end_session(str(data.get('session_id', '')))
            return jsonify({'success': True})

        @self.app.route('/api/painter/frame', methods=['POST'])
        def painter_grab_frame():
            """Freeze the current camera frame into the painting session."""
            import base64 as b64mod
            data = request.get_json() or {}
            session_id = str(data.get('session_id', ''))
            try:
                with urllib.request.urlopen('http://127.0.0.1:8001/latest_frame.jpg',
                                            timeout=2) as resp:
                    jpeg = resp.read()
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    raise PainterError('Could not decode camera frame')
                frame_id = self.painter_store.add_frame(session_id, frame)
                return jsonify({'success': True, 'frame_id': frame_id,
                                'image': b64mod.b64encode(jpeg).decode('ascii'),
                                'width': frame.shape[1], 'height': frame.shape[0]})
            except PainterError as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            except Exception as e:
                self.logger.error(f"Painter frame grab failed: {e}")
                return jsonify({'success': False,
                                'error': f'Could not grab frame: {e}'}), 502

        @self.app.route('/api/painter/session/frames', methods=['GET'])
        def painter_session_frames():
            """Re-fetch a session's frozen frames (browser reload recovery)."""
            import base64 as b64mod
            session_id = request.args.get('session_id', '')
            if not self.painter_store.has_session(session_id):
                return jsonify({'success': False, 'error': 'Session not found'}), 404
            frames = []
            for frame_id, frame in self.painter_store.list_frames(session_id):
                ok, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
                if ok:
                    frames.append({
                        'frame_id': frame_id,
                        'image': b64mod.b64encode(jpeg.tobytes()).decode('ascii'),
                        'width': frame.shape[1], 'height': frame.shape[0]})
            return jsonify({'success': True, 'frames': frames})

        @self.app.route('/api/painter/preview', methods=['POST'])
        def painter_preview():
            """Bake a LUT from the current strokes; return the spray-preview
            overlay (BGRA PNG, alpha = mask) for the displayed frame."""
            import base64 as b64mod
            data = request.get_json() or {}
            try:
                session_id = str(data.get('session_id', ''))
                frame_id = str(data.get('frame_id', ''))
                sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
                strokes = validate_strokes(data.get('strokes', []))
                base_profile = None
                base_name = str(data.get('base_profile', '') or '').strip()
                if base_name:
                    base_profile = self.lut_profile_manager.load(base_name)
                fg, bg = collect_class_pixels(
                    self.painter_store, session_id, strokes, base_profile)
                counts = {'weed': int(fg.shape[0]), 'background': int(bg.shape[0]),
                          'required': MIN_CLASS_PIXELS}
                if fg.shape[0] == 0 or bg.shape[0] == 0:
                    # Painting has just started — report what's still missing
                    return jsonify({'success': True, 'overlay': None,
                                    'swatch': None, 'counts': counts})
                frame = self.painter_store.get_frame(session_id, frame_id)
                overlay, swatch, coverage = preview_images(
                    frame, fg, bg, sensitivity,
                    store=self.painter_store, session_id=session_id)
                return jsonify({'success': True,
                                'overlay': b64mod.b64encode(overlay).decode('ascii'),
                                'swatch': b64mod.b64encode(swatch).decode('ascii'),
                                'coverage': round(coverage * 100, 1),
                                'counts': counts})
            except (PainterError, LUTProfileError) as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            except Exception as e:
                self.logger.error(f"Painter preview failed: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/painter/save', methods=['POST'])
        def painter_save():
            """Persist the painted profile; optionally apply it to the OWL."""
            data = request.get_json() or {}
            try:
                session_id = str(data.get('session_id', ''))
                name = str(data.get('name', '')).strip().lower()
                sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
                apply_now = bool(data.get('apply', False))
                strokes = validate_strokes(data.get('strokes', []))
                base_profile = None
                base_name = str(data.get('base_profile', '') or '').strip()
                if base_name:
                    base_profile = self.lut_profile_manager.load(base_name)
                fg, bg = collect_class_pixels(
                    self.painter_store, session_id, strokes, base_profile)
                thumb = None
                thumb_frame_id = str(data.get('thumbnail_frame_id', '') or '')
                if thumb_frame_id:
                    try:
                        thumb = make_thumbnail_jpeg(
                            self.painter_store.get_frame(session_id, thumb_frame_id))
                    except PainterError:
                        pass
                frames_count = len({s['frame_id'] for s in strokes})
                meta = self.lut_profile_manager.save(
                    name, fg, bg, strokes=strokes, thumbnail_jpeg=thumb,
                    frames=frames_count)
                if apply_now and self.mqtt_client:
                    self._apply_lut_profile(name, sensitivity)
                return jsonify({'success': True, 'meta': meta, 'applied': apply_now})
            except (PainterError, LUTProfileError) as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            except Exception as e:
                self.logger.error(f"Painter save failed: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/painter/profiles', methods=['GET'])
        def painter_profiles():
            """List saved LUT profiles plus the active one."""
            state = self.mqtt_client.get_state() if self.mqtt_client else {}
            return jsonify({'success': True,
                            'profiles': self.lut_profile_manager.list_profiles(),
                            'active': state.get('lut_profile', ''),
                            'sensitivity': state.get('lut_sensitivity', 50)})

        @self.app.route('/api/painter/profiles/delete', methods=['POST'])
        def painter_profile_delete():
            data = request.get_json() or {}
            name = str(data.get('name', '')).strip().lower()
            try:
                self.lut_profile_manager.delete(name)
                if self.mqtt_client:
                    self.mqtt_client._send_command('list_lut_profiles')
                return jsonify({'success': True})
            except LUTProfileError as e:
                return jsonify({'success': False, 'error': str(e)}), 400

        @self.app.route('/api/painter/apply', methods=['POST'])
        def painter_apply():
            """Make a saved profile active on the OWL (and persist)."""
            data = request.get_json() or {}
            name = str(data.get('name', '')).strip().lower()
            try:
                sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Invalid sensitivity'}), 400
            if not name or not self.lut_profile_manager.exists(name):
                return jsonify({'success': False, 'error': f'Unknown profile: {name}'}), 400
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            self._apply_lut_profile(name, sensitivity)
            return jsonify({'success': True})

        @self.app.route('/api/painter/swatch')
        def painter_swatch():
            """PNG swatch of the colours a saved profile sprays at a given
            sensitivity — the LUT made visible."""
            from utils.lut_manager import lut_swatch_png
            name = str(request.args.get('name', '')).strip().lower()
            try:
                sensitivity = max(0, min(100, int(request.args.get('sensitivity', 50))))
            except (TypeError, ValueError):
                sensitivity = 50
            try:
                lut = self.lut_profile_manager.load_and_bake(name, sensitivity)
                png, coverage = lut_swatch_png(lut)
                return Response(png, mimetype='image/png',
                                headers={'Cache-Control': 'no-store',
                                         'X-Coverage': f'{coverage * 100:.1f}'})
            except LUTProfileError as e:
                return jsonify({'success': False, 'error': str(e)}), 404

        @self.app.route('/api/painter/sensitivity', methods=['POST'])
        def painter_sensitivity():
            """Live sensitivity slider (config tab, LUT mode)."""
            data = request.get_json() or {}
            try:
                sensitivity = max(0, min(100, int(data.get('value', 50))))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Invalid sensitivity'}), 400
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            self.mqtt_client._send_command('set_lut_sensitivity', value=sensitivity)
            self._persist_config_change('GreenOnBrown', 'lut_sensitivity',
                                        str(sensitivity))
            return jsonify({'success': True})

        @self.app.route('/api/update_gps', methods=['POST'])
        def update_gps():
            # Deliberately tokenless: the kiosk browser's geolocation push
            # goes through the shared apiRequest, which never attaches
            # X-Device-Token. The phone app posts the same shape.
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            gps_data = request.get_json(silent=True) or {}
            try:
                lat = float(gps_data['latitude'])
                lon = float(gps_data['longitude'])
            except (KeyError, TypeError, ValueError):
                return jsonify({'success': False,
                                'error': 'latitude and longitude (numbers) required'})
            # Optional fields pass through only when present and numeric —
            # absent data is omitted, never defaulted (fail-safe metadata).
            extra = {}
            for key in ('accuracy', 'altitude', 'heading', 'timestamp'):
                value = gps_data.get(key)
                if value is None:
                    continue
                try:
                    extra[key] = float(value)
                except (TypeError, ValueError):
                    pass
            # Browser geolocation and Android both report speed in m/s;
            # the EXIF pipeline speaks km/h.
            try:
                if gps_data.get('speed') is not None:
                    extra['speed_kmh'] = float(gps_data['speed']) * 3.6
                elif gps_data.get('speed_kmh') is not None:
                    extra['speed_kmh'] = float(gps_data['speed_kmh'])
            except (TypeError, ValueError):
                pass
            if gps_data.get('source') in GPS_PUSH_SOURCES:
                extra['source'] = gps_data['source']
            result = self.mqtt_client.update_gps(lat, lon,
                                                 accuracy=extra.get('accuracy'),
                                                 timestamp=extra.get('timestamp'),
                                                 extra=extra)
            return jsonify(result)

        @self.app.route('/api/system_stats')
        def system_stats():
            mqtt_state = {}
            if self.mqtt_client:
                mqtt_state = self.mqtt_client.get_state()

            stats = self.get_system_stats()

            # If systemd can't see owl.py but MQTT heartbeat confirms it's running, trust MQTT.
            # This handles manual launches (python owl.py) and non-Pi platforms.
            if not stats['owl_running'] and mqtt_state.get('owl_running', False):
                stats['owl_running'] = True

            cloud = cloud_provision.read_cloud_config(self.controller_ini_path)
            stats.update({
                'detection_mode': mqtt_state.get('detection_mode', 1),  # 0=spot, 1=off, 2=blanket
                # The detector the OWL is running, a switch it is still
                # loading, and why the last load failed (None = fine)
                'algorithm': mqtt_state.get('algorithm', 'exhsv'),
                'algorithm_pending': mqtt_state.get('algorithm_pending'),
                'model_available': mqtt_state.get('model_available', False),
                # What AI this OWL can run (utils/ai_capability.py); None
                # until the OWL reports it
                'ai': mqtt_state.get('ai'),
                # Speed of AI detection (local only, they change every frame)
                'ai_fps': mqtt_state.get('ai_fps'),
                'ai_inference_ms': mqtt_state.get('ai_inference_ms'),
                # Largest upload nginx lets through, MB (0 = no limit, None =
                # no nginx). 1 = a unit that still needs model_support_setup.sh
                'model_upload_max_mb': nginx_upload_limit_mb(),
                # The last Run on / Delete and how it ended (refusals included)
                'model_action': mqtt_state.get('model_action'),
                'model_download': mqtt_state.get('model_download'),
                # AI tab data
                'available_models': mqtt_state.get('available_models', []),
                'current_model': mqtt_state.get('current_model', ''),
                'model_classes': mqtt_state.get('model_classes', {}),
                'detect_classes': mqtt_state.get('detect_classes', []),
                'map_classes': mqtt_state.get('map_classes', []),
                # Config slider params (GoB thresholds)
                'exg_min': mqtt_state.get('exg_min'),
                'exg_max': mqtt_state.get('exg_max'),
                'hue_min': mqtt_state.get('hue_min'),
                'hue_max': mqtt_state.get('hue_max'),
                'saturation_min': mqtt_state.get('saturation_min'),
                'saturation_max': mqtt_state.get('saturation_max'),
                'brightness_min': mqtt_state.get('brightness_min'),
                'brightness_max': mqtt_state.get('brightness_max'),
                'min_detection_area': mqtt_state.get('min_detection_area', 10),
                'min_detection_area_percent': mqtt_state.get('min_detection_area_percent', 0.0),
                'confidence': mqtt_state.get('confidence', 0.5),
                'crop_buffer_px': mqtt_state.get('crop_buffer_px', 20),
                'algorithm_error': mqtt_state.get('algorithm_error'),
                'class_warning': mqtt_state.get('class_warning'),
                'fault': mqtt_state.get('fault'),
                # v3.27 spray owner: what was asked, what the nozzles do and
                # why they differ; every active fault
                'spray': mqtt_state.get('spray'),
                # Seconds since owl.py last sent its state: over 5, spray, mapping
                # and detection_mode are old, whatever owl_running says. None =
                # nothing received since this dashboard started.
                'state_age_s': mqtt_state.get('state_age_s'),
                # What is being logged for the map (utils/detection_log.py)
                'mapping': mqtt_state.get('mapping') or {},
                'faults': mqtt_state.get('faults') or [],
                'config_name': mqtt_state.get('config_name', ''),
                'config_unsaved': mqtt_state.get('config_unsaved', False),
                'config_source': mqtt_state.get('config_source', ''),
                # Painted LUT profiles
                'lut_profile': mqtt_state.get('lut_profile', ''),
                'lut_sensitivity': mqtt_state.get('lut_sensitivity', 50),
                'available_lut_profiles': mqtt_state.get('available_lut_profiles', []),
                # Tracking
                'tracking_enabled': mqtt_state.get('tracking_enabled', False),
                'track_params': mqtt_state.get('track_params') or {},
                # Nozzles (None on older OWLs) and the ones a nozzle test
                # has on
                'relay_num': mqtt_state.get('relay_num'),
                'nozzle_test': mqtt_state.get('nozzle_test') or [],
                # GPS (additive): best-source fix as seen by owl.py — lets
                # the phone confirm its pushed position is actually in use.
                # Coordinates only when there is a fix, never 0.0 defaults.
                'gps_fix': mqtt_state.get('gps_fix', False),
                'gps_source': mqtt_state.get('gps_source'),
                'gps_latitude': mqtt_state.get('gps_best_lat') if mqtt_state.get('gps_fix') else None,
                'gps_longitude': mqtt_state.get('gps_best_lon') if mqtt_state.get('gps_fix') else None,
                'gps_accuracy': mqtt_state.get('gps_best_accuracy') if mqtt_state.get('gps_fix') else None,
                # Ground speed from whichever source has the fix, for display.
                # speed_kmh below is the spray-timing speed, which phone GPS
                # deliberately never feeds.
                'gps_speed_kmh': mqtt_state.get('gps_speed_kmh') if mqtt_state.get('gps_fix') else None,
                # Fix detail (additive, v3.28): satellites in use, HDOP, the
                # GGA fix type (1 GPS, 2 DGPS, 4 RTK fixed, 5 RTK float) and
                # the age of the fix. None without a fix, from a source that
                # does not report it, or on an older owl.py. gps_accuracy
                # above is metres only since v3.28 (it carried HDOP for NMEA
                # receivers before).
                'gps_satellites': mqtt_state.get('gps_satellites') if mqtt_state.get('gps_fix') else None,
                'gps_hdop': mqtt_state.get('gps_hdop') if mqtt_state.get('gps_fix') else None,
                'gps_fix_quality': mqtt_state.get('gps_fix_quality') if mqtt_state.get('gps_fix') else None,
                'gps_fix_age_s': mqtt_state.get('gps_fix_age_s') if mqtt_state.get('gps_fix') else None,
                # Spray timing (additive, v3.17): who owns the timing
                # (device-gps | controller | config), the speed it uses,
                # frame-capture-to-relay latency and the farmer-facing speed
                # warning. None/'' on older OWLs.
                'avg_loop_time_ms': mqtt_state.get('avg_loop_time_ms'),
                'actuation_source': mqtt_state.get('actuation_source'),
                'speed_kmh': mqtt_state.get('speed_kmh'),
                'latency_ms': mqtt_state.get('latency_ms'),
                'speed_warning': mqtt_state.get('speed_warning') or '',
                # Nozzle distance / spray length for travel timing, and
                # whether the distance was ever entered (None on older OWLs)
                'offset_cm': mqtt_state.get('offset_cm'),
                'actuation_length_cm': mqtt_state.get('actuation_length_cm'),
                'offset_configured': mqtt_state.get('offset_configured'),
                'travel_timing': mqtt_state.get('travel_timing'),
                # Camera resolution
                'resolution_width': mqtt_state.get('resolution_width', 0),
                'resolution_height': mqtt_state.get('resolution_height', 0),
                'requested_resolution_width': mqtt_state.get('requested_resolution_width', 0),
                'requested_resolution_height': mqtt_state.get('requested_resolution_height', 0),
                'resolution_clamped': mqtt_state.get('resolution_clamped', False),
                'allow_high_resolution': mqtt_state.get('allow_high_resolution', False),
                # Hardware
                'rpi_version': mqtt_state.get('rpi_version', 'unknown'),
                # Cloud (Noktura) link — for the connectivity indicator.
                # Read from [Cloud] per request: the app provisions the
                # cloud while the dashboard is running.
                'cloud_enabled': cloud['enabled'],
                'cloud_connected': self.mqtt_client.get_cloud_connected() if self.mqtt_client else None,
                'cloud_device_id': cloud['device_id'] or '',
                'cloud_portal_url': cloud['portal_url'] or '',
                # False = NTP has not set the clock, so the bridge's TLS
                # cannot connect yet (no RTC on the Pi). None = unknown.
                'clock_synced': cloud_provision.clock_synced() if cloud['enabled'] else None,
                # Device identity — the phone app dedupes saved OWLs on
                # these (additive fields, no contract bump). The serial is
                # the strong key; hostname defaults (owl-1) collide across
                # self-installed units.
                'hostname': socket.gethostname(),
                'device_serial': get_device_serial(),
                # Trust-chain identity (additive): tier, key fingerprint,
                # Noktura serial. The app's Cloud card compares the
                # fingerprint with Noktura's record for this serial.
                'identity': read_identity(),
                # Data collection (additive): live capture settings as the
                # OWL applied them, and the current session's metadata.
                'capture': mqtt_state.get('capture'),
                'session_metadata': clean_session_metadata(mqtt_state.get('session_metadata')),
            })

            return jsonify(stats)

        @self.app.route('/api/algorithm/set', methods=['POST'])
        def set_algorithm():
            """Set detection algorithm via MQTT command.

            Refused (400, plain reason) when this OWL cannot run it: AI on a
            unit with no AI installed, or lut with no painted profile. lut
            uses the OWL's current profile. The config is saved only once the
            OWL reports the new detector running
            (_persist_algorithm_when_running).
            """
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                algorithm = data.get('algorithm', '').lower()
                if algorithm not in ConfigValidator.VALID_ALGORITHMS:
                    return jsonify({'success': False, 'error': f'Invalid algorithm: {algorithm}'}), 400
                owl_state = self.mqtt_client.get_state()
                reason = algorithm_refusal(algorithm, owl_state.get('ai'),
                                           owl_state.get('lut_profile'))
                if reason:
                    return jsonify({'success': False, 'error': reason}), 400
                result = self.mqtt_client._send_command('set_algorithm', value=algorithm)
                if result.get('success'):
                    self._persist_algorithm_when_running(algorithm)
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting algorithm: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/camera/set_max_resolution', methods=['POST'])
        def set_max_resolution():
            """Persist max camera resolution to config (copy-on-write safe).

            Used by the recording resolution warning to change resolution
            before restarting OWL. Does NOT update runtime state — caller
            must restart OWL for the change to take effect.
            """
            try:
                self._persist_config_change('Camera', 'resolution_width', '1456')
                self._persist_config_change('Camera', 'resolution_height', '1088')
                return jsonify({
                    'success': True,
                    'message': 'Resolution set to 1456x1088. Restart OWL to apply.'
                })
            except Exception as e:
                self.logger.error(f"Error setting max resolution: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/camera/set_allow_high_resolution', methods=['POST'])
        def set_allow_high_resolution():
            """Persist [Camera] allow_high_resolution to config (copy-on-write safe).

            Used by the high-res warning modal to bypass the Pi 3/4 safety
            clamp before restarting OWL. Does NOT update runtime state —
            caller must restart OWL for the change to take effect.
            """
            try:
                data = request.get_json(silent=True) or {}
                try:
                    value = parse_switch(data.get('value', True))
                except ValueError as e:
                    return jsonify({'success': False, 'error': str(e)}), 400
                self._persist_config_change('Camera', 'allow_high_resolution', 'True' if value else 'False')
                return jsonify({
                    'success': True,
                    'message': f'allow_high_resolution set to {value}. Restart OWL to apply.'
                })
            except Exception as e:
                self.logger.error(f"Error setting allow_high_resolution: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/frame.jpg')
        def frame_jpg():
            """Single current frame as a plain GET. The phone app's
            save-frame button hands this URL to Android's DownloadManager,
            which can only GET (the kiosk keeps using POST /api/download_frame)."""
            try:
                with urllib.request.urlopen('http://127.0.0.1:8001/latest_frame.jpg',
                                            timeout=2) as response:
                    frame_data = response.read()
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                return Response(
                    frame_data,
                    mimetype='image/jpeg',
                    headers={'Content-Disposition':
                             f'attachment; filename=owl_frame_{timestamp}.jpg'})
            except urllib.error.URLError as e:
                self.logger.error(f"Error proxying frame download: {e}")
                return jsonify(
                    {'error': 'Failed to retrieve frame from OWL. Is it running?'}), 503
            except Exception as e:
                self.logger.error(f"Unexpected error during frame download: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/download_frame', methods=['POST'])
        def download_frame():
            # This endpoint now acts as a proxy to fetch the frame from owl.py's server
            stream_url = 'http://127.0.0.1:8001/latest_frame.jpg'
            try:
                with urllib.request.urlopen(stream_url, timeout=2) as response:
                    frame_data = response.read()

                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                filename = f'owl_frame_{timestamp}.jpg'

                return Response(
                    frame_data,
                    mimetype='image/jpeg',
                    headers={'Content-Disposition': f'attachment; filename={filename}'}
                )
            except urllib.error.URLError as e:
                self.logger.error(f"Error proxying frame download: {e}")
                return jsonify(
                    {'error': 'Failed to retrieve frame from OWL. Is it running?'}), 503  # Service Unavailable
            except Exception as e:
                self.logger.error(f"Unexpected error during frame download: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/video_feed')
        def video_feed():
            """Proxy MJPEG stream from owl.py's built-in server."""
            stream_url = 'http://127.0.0.1:8001/stream.mjpg'

            def generate():
                try:
                    resp = urllib.request.urlopen(stream_url, timeout=5)
                    while True:
                        chunk = resp.read(4096)
                        if not chunk:
                            break
                        yield chunk
                except (urllib.error.URLError, OSError):
                    # Stream unavailable — send a single-frame "no signal" JPEG
                    pass

            return Response(generate(),
                            mimetype='multipart/x-mixed-replace; boundary=frame')

        @self.app.route('/static/<path:filename>')
        def static_files(filename):
            return send_from_directory(self.app.static_folder, filename)

        shared_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'shared')

        @self.app.route('/shared/<path:filename>')
        def shared_static(filename):
            return send_from_directory(shared_dir, filename)

        @self.app.route('/api/usb_storage')
        def api_usb_storage():
            devices = self.get_usb_storage_info()
            return jsonify(devices)

        @self.app.route('/api/browse_files', methods=['POST'])
        def api_browse_files():
            data = request.get_json() or {}
            directory = data.get('directory', '/media')

            # Security: only allow browsing under /media
            if usb_path(directory) is None:
                return jsonify({
                    'files': [],
                    'directory': directory,
                    'error': 'Directory access denied'
                })

            files = self.browse_files(directory)

            # Add parent directory option (except for /media root)
            if directory != '/media' and directory.startswith('/media'):
                parent_dir = str(Path(directory).parent)
                if parent_dir.startswith('/media'):
                    files.insert(0, {
                        'name': '.. (Parent Directory)',
                        'path': parent_dir,
                        'size': 0,
                        'is_directory': True,
                        'modified': '',
                        'size_formatted': 'Directory',
                        'is_parent': True
                    })

            return jsonify({
                'files': files,
                'directory': directory,
                'total_items': len(files)
            })

        @self.app.route('/api/navigate_directory', methods=['POST'])
        def api_navigate_directory():
            data = request.get_json() or {}
            directory = data.get('directory', '/media')

            # Security check
            if usb_path(directory) is None:
                return jsonify({'error': 'Directory access denied'}), 403

            if not os.path.exists(directory) or not os.path.isdir(directory):
                return jsonify({'error': 'Directory not found'}), 404

            files = self.browse_files(directory)

            # Add breadcrumb navigation
            breadcrumbs = []
            current_path = '/media'
            breadcrumbs.append({'name': 'USB Storage', 'path': current_path})

            if directory != '/media':
                path_parts = Path(directory).relative_to('/media').parts
                for part in path_parts:
                    current_path = os.path.join(current_path, part)
                    breadcrumbs.append({'name': part, 'path': current_path})

            return jsonify({
                'files': files,
                'directory': directory,
                'breadcrumbs': breadcrumbs,
                'can_go_up': directory != '/media' and directory.startswith('/media')
            })

        @self.app.route('/api/download_file')
        def api_download_file():
            path = usb_path(request.args.get('path', ''))
            if path is None or not os.path.isfile(path):
                return "File not found", 404
            return send_file(path, as_attachment=True)

        # Logs: /api/support/bundle (utils/support_bundle.py). The old
        # tokenless /api/download_logs zipped logs/ unredacted, Wi-Fi
        # passwords included.

        # ------------------------------------------------------------------
        # Data Downloads (separate page — local filesystem, no MQTT)
        # ------------------------------------------------------------------

        @self.app.route('/downloads')
        def downloads_page():
            return render_template('downloads.html')

        @self.app.route('/api/downloads/sessions')
        def api_downloads_sessions():
            """List local recording sessions."""
            save_dir = self._get_save_directory()
            if not save_dir or not os.path.isdir(save_dir):
                return jsonify({'sessions': [], 'storage': None,
                                'error': 'Save directory not configured or not found'})

            try:
                sessions = scan_sessions(save_dir)
            except OSError as e:
                self.logger.error(f"Error scanning sessions: {e}")
                return jsonify({'sessions': [], 'error': str(e)}), 500

            # Storage info
            storage = None
            try:
                usage = shutil.disk_usage(save_dir)
                storage = {
                    'used_mb': round(usage.used / 1048576),
                    'total_mb': round(usage.total / 1048576),
                    'free_mb': round(usage.free / 1048576),
                }
            except OSError:
                pass

            return jsonify({'sessions': sessions, 'storage': storage})

        def _validate_session_path(session_id):
            """Resolve and validate a session_id to a filesystem path.

            session_id can be:
              - "YYYYMMDD" (legacy flat structure)
              - "YYYYMMDD/<session folder>" (per-session structure)

            Returns (session_path, error_response) — error_response is None on success.
            """
            if not is_session_id(session_id):
                return None, (jsonify({'error': 'Invalid session ID'}), 400)

            save_dir = self._get_save_directory()
            if not save_dir:
                return None, (jsonify({'error': 'Save directory not configured'}), 500)

            session_path = os.path.join(save_dir, session_id)
            if not os.path.realpath(session_path).startswith(os.path.realpath(save_dir)):
                return None, (jsonify({'error': 'Invalid path'}), 400)

            if not os.path.isdir(session_path):
                return None, (jsonify({'error': 'Session not found'}), 404)

            return session_path, None

        @self.app.route('/api/downloads/session/<path:session_id>')
        def api_downloads_session_zip(session_id):
            """Serve a recording session as a streamed ZIP.

            ZIP_STORED (JPEGs don't compress) streamed straight from disk:
            a multi-GB session must never hit /tmp (tmpfs on Trixie, next
            to the detection loop's RAM) — the old temp file was also
            leaked on every request. X-Total-Bytes carries the raw payload
            size for client progress.
            """
            session_path, err = _validate_session_path(session_id)
            if err:
                return err

            try:
                pairs = []
                for f in sorted(os.listdir(session_path)):
                    fpath = os.path.join(session_path, f)
                    if os.path.isfile(fpath):
                        pairs.append((f, fpath))

                safe_name = session_id.replace('/', '_')
                filename = f'owl_{safe_name}.zip'
                total_bytes = sum(os.path.getsize(p) for _, p in pairs)
                response = Response(stream_zip(pairs), mimetype='application/zip')
                response.headers['Content-Disposition'] = f'attachment; filename={filename}'
                response.headers['X-Total-Bytes'] = str(total_bytes)
                return response
            except Exception as e:
                self.logger.error(f"Error creating session ZIP: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/downloads/session/<path:session_id>/files')
        def api_downloads_session_files(session_id):
            """List images in a recording session."""
            session_path, err = _validate_session_path(session_id)
            if err:
                return err

            files = []
            for f in sorted(os.listdir(session_path)):
                fpath = os.path.join(session_path, f)
                if os.path.isfile(fpath) and f.lower().endswith(('.jpg', '.jpeg', '.png')):
                    stat = os.stat(fpath)
                    files.append({
                        'filename': f,
                        'size': stat.st_size,
                        'modified': stat.st_mtime,
                    })

            return jsonify({'files': files, 'session_id': session_id})

        @self.app.route('/api/downloads/session/<path:session_id>/locations')
        def api_downloads_session_locations(session_id):
            """GeoJSON of where a session's images were taken (Map tab).

            Point features come from the locations.jsonl sidecar written at
            save time; sessions recorded before the sidecar existed fall
            back to a capped EXIF scan of the JPEGs. Any track_*.geojson in
            the session dir (TrackRecorder) is appended as LineString
            feature(s) so the collection is directly QGIS-importable.
            """
            session_path, err = _validate_session_path(session_id)
            if err:
                return err

            try:
                result = read_session_locations(session_path)
                if result is not None:
                    features, total, truncated = result
                    source = 'sidecar'
                else:
                    features, total, truncated = scan_exif_locations(session_path)
                    source = 'exif'
                    if not features:
                        # Candidates without GPS are not locations — an
                        # untagged legacy session reports an honest zero.
                        source, total, truncated = 'none', 0, False

                features.extend(read_session_tracks(session_path))

                return jsonify({
                    'type': 'FeatureCollection',
                    'source': source,
                    'count': total,
                    'truncated': truncated,
                    'features': features,
                })
            except Exception as e:
                self.logger.error(f"Error reading session locations: {e}")
                return jsonify({'error': str(e)}), 500

        @self.app.route('/api/downloads/file/<path:session_id>/<filename>')
        def api_downloads_serve_file(session_id, filename):
            """Serve an individual image file for preview."""
            from werkzeug.utils import secure_filename as sf

            session_path, err = _validate_session_path(session_id)
            if err:
                return err

            safe_name = sf(filename)
            if not safe_name:
                return jsonify({'error': 'Invalid filename'}), 400

            save_dir = self._get_save_directory()
            file_path = os.path.join(session_path, safe_name)
            if not os.path.realpath(file_path).startswith(os.path.realpath(save_dir)):
                return jsonify({'error': 'Invalid path'}), 400

            if not os.path.isfile(file_path):
                return "File not found", 404

            return send_file(file_path)

        def _is_recording_into(session_id):
            """True while recording is on and session_id is (or holds) the
            newest session, the one the recorder is writing."""
            mqtt_state = self.mqtt_client.get_state() if self.mqtt_client else {}
            if not mqtt_state.get('image_sample_enable'):
                return False
            sessions = scan_sessions(self._get_save_directory())
            if not sessions:
                return False
            newest = sessions[0]['session_id']
            return newest == session_id or newest.startswith(session_id + '/')

        @self.app.route('/api/downloads/session/<path:session_id>/metadata', methods=['GET'])
        def api_downloads_session_metadata(session_id):
            """Farmer-entered metadata of one recorded session."""
            session_path, err = _validate_session_path(session_id)
            if err:
                return err
            return jsonify({'success': True,
                            'metadata': clean_session_metadata(read_session_file(session_path))})

        @self.app.route('/api/downloads/session/<path:session_id>/metadata', methods=['POST'])
        def api_downloads_session_metadata_save(session_id):
            """Add or correct a recorded session's metadata (session_metadata.json,
            which travels in the session ZIP to Noktura). Written straight to
            the session folder: the OWL's own metadata state belongs to the
            session being recorded."""
            session_path, err = _validate_session_path(session_id)
            if err:
                return err
            if _is_recording_into(session_id):
                return jsonify({'success': False, 'error': 'This session is recording now. '
                                                           'Stop recording first.'}), 409
            data = request.get_json(silent=True) or {}
            updates = data.get('metadata')
            if not isinstance(updates, dict):
                return jsonify({'success': False, 'error': 'metadata must be an object'}), 400
            try:
                metadata = merge_session_file(session_path, updates)
            except OSError as e:
                self.logger.error(f"Could not save session metadata for {session_id}: {e}")
                return jsonify({'success': False, 'error': 'Could not save the session details'}), 500
            self.logger.info(f"Session metadata updated: {session_id}")
            return jsonify({'success': True, 'metadata': metadata})

        @self.app.route('/api/downloads/session/<path:session_id>', methods=['DELETE'])
        def api_downloads_delete_session(session_id):
            """Delete a recording session directory (token-guarded;
            legacy no-token devices still accept headerless deletes)."""
            denied = self._check_device_token()
            if denied is not None:
                return denied

            session_path, err = _validate_session_path(session_id)
            if err:
                return err

            # Never delete the session being written: the ImageRecorder
            # workers ENOENT-storm and the recording silently dies. The
            # active session is the newest one while recording is on.
            if _is_recording_into(session_id):
                return jsonify({'error': 'This session is recording now. '
                                         'Stop recording first.'}), 409

            # Nor the run the OWL is uploading to Noktura itself (or its day
            # folder): the phone's "Free up space on the OWL" lands here.
            mqtt_state = self.mqtt_client.get_state() if self.mqtt_client else {}
            if transfer_covers(mqtt_state.get('data_transfer'), session_id):
                return jsonify({'error': 'The OWL is uploading this run to Noktura now. '
                                         'Try again when it has finished.'}), 409

            try:
                shutil.rmtree(session_path)
                self.logger.info(f"Deleted session: {session_path}")

                # Clean up empty parent date directory
                parent = os.path.dirname(session_path)
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)

                return jsonify({'success': True})
            except OSError as e:
                self.logger.error(f"Error deleting session: {e}")
                return jsonify({'error': str(e)}), 500

        # ------------------------------------------------------------------
        # End Downloads routes
        # ------------------------------------------------------------------

        # ------------------------------------------------------------------
        # Session metadata
        # ------------------------------------------------------------------

        @self.app.route('/api/session/metadata', methods=['GET'])
        def get_session_metadata():
            """Get current session metadata from MQTT state."""
            if not self.mqtt_client:
                return jsonify(clean_session_metadata({}))
            state = self.mqtt_client.get_state()
            return jsonify(clean_session_metadata(state.get('session_metadata')))

        @self.app.route('/api/session/metadata', methods=['POST'])
        def set_session_metadata():
            """Save session metadata — writes to session_metadata.json on the OWL.
            Fields left out keep their current values (older app builds send
            only four of them)."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                metadata = clean_session_metadata(self.mqtt_client.get_state().get('session_metadata'))
                metadata.update({k: v for k, v in clean_session_metadata(data).items() if k in data})
                result = self.mqtt_client._send_command('set_session_metadata', **metadata)
                return jsonify(result)
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)}), 500

        # ------------------------------------------------------------------
        # Data collection: the same /api/collect/* contract as the networked
        # controller (controller/networked/networked.py), so the shared
        # collect_form.js and owl-app work against either. Differences: one
        # OWL, settings persist in the active config, and Start does not
        # switch detection off (recording while spraying still works).
        # ------------------------------------------------------------------

        def _recording_locked_response():
            reason = (f'{self._get_controller_type().upper()} controller '
                      f'active - use physical switches')
            return jsonify({'success': False, 'error': reason}), 409

        @self.app.route('/api/collect/config')
        def collect_config():
            ctrl = self._read_controller_ini()
            language = ctrl.get('Collect', 'language', fallback='en').strip().lower()
            state = self.mqtt_client.get_state() if self.mqtt_client else {}
            return jsonify({
                'presets': {k: list(v) for k, v in presets_from_config(ctrl).items()},
                'capture': self._capture_settings(),
                'language': language if language in COLLECT_LANGUAGES else 'en',
                'last_pick': load_last_pick(ctrl),
                'recording': bool(state.get('image_sample_enable')),
                'metadata': clean_session_metadata(state.get('session_metadata')),
            })

        def _save_custom_crops(value):
            try:
                write_ini_section(self.controller_ini_path, 'Collect', {CUSTOM_CROPS_KEY: value})
            except OSError as e:
                self.logger.error(f"Could not save [Collect] {CUSTOM_CROPS_KEY}: {e}")
                return False
            return True

        @self.app.route('/api/collect/crops', methods=['POST'])
        def collect_crops_add():
            """Add a crop from the record form's "+ Add crop", saved straight
            away as [Collect] custom_crops. Same contract as networked."""
            data = request.get_json(silent=True) or {}
            try:
                slug, value = add_custom_crop(self._read_controller_ini(), data.get('name'))
            except ValueError as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            if value is not None and not _save_custom_crops(value):
                return jsonify({'success': False, 'error': 'Could not save the crop on the OWL'}), 500
            presets = presets_from_config(self._read_controller_ini())
            return jsonify({'success': True, 'crop': slug,
                            'presets': {k: list(v) for k, v in presets.items()}})

        @self.app.route('/api/collect/crops/<slug>', methods=['DELETE'])
        def collect_crops_remove(slug):
            value = remove_custom_crop(self._read_controller_ini(), slug)
            if value is None:
                return jsonify({'success': False, 'error': 'Not one of your crops'}), 404
            if not _save_custom_crops(value):
                return jsonify({'success': False, 'error': 'Could not save on the OWL'}), 500
            presets = presets_from_config(self._read_controller_ini())
            return jsonify({'success': True, 'presets': {k: list(v) for k, v in presets.items()}})

        @self.app.route('/api/collect/settings', methods=['POST'])
        def collect_settings():
            """Validate capture settings, save them to the active config and
            apply them live (set_capture_params) without a restart."""
            data = request.get_json(silent=True) or {}
            values = {}
            for key, raw in (data.get('capture') or {}).items():
                if key not in COLLECT_CAPTURE_DEFAULTS:
                    continue
                try:
                    values[key] = coerce_capture_value(key, raw)
                except (TypeError, ValueError) as e:
                    return jsonify({'success': False, 'error': str(e)}), 400
            language = None
            if 'language' in data:
                language = str(data['language']).strip().lower()
                if language not in COLLECT_LANGUAGES:
                    return jsonify({'success': False, 'error': 'language must be en or da'}), 400
            if not values and language is None:
                return jsonify({'success': False, 'error': 'No settings given'}), 400
            if language is not None:
                try:
                    write_ini_section(self.controller_ini_path, 'Collect', {'language': language})
                except OSError as e:
                    self.logger.warning(f"Could not save [Collect] language: {e}")
            for key, value in values.items():
                section = 'Camera' if key == 'max_gain' else 'DataCollection'
                self._persist_config_change(section, key, ini_value(value))
            live = False
            if values and self.mqtt_client:
                result = self.mqtt_client._send_command('set_capture_params', params=values)
                live = bool(result.get('success'))
            return jsonify({'success': True, 'capture': self._capture_settings(), 'live': live})

        @self.app.route('/api/collect/start', methods=['POST'])
        def collect_start():
            """One press of Record: metadata (with a run id), then recording on."""
            if self._is_hardware_locked('recording'):
                return _recording_locked_response()
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
            data = request.get_json(silent=True) or {}
            metadata = clean_session_metadata(data.get('metadata'))
            metadata['run_id'] = uuid.uuid4().hex[:12]
            try:
                write_ini_section(self.controller_ini_path, 'Collect', last_pick_values(metadata))
            except OSError as e:
                self.logger.warning(f"Could not save the last record choices: {e}")
            result = self.mqtt_client._send_command('set_session_metadata', **metadata)
            if result.get('success'):
                result = self.mqtt_client.set_image_sample_enable(True)
            if not result.get('success'):
                return jsonify({'success': False,
                                'error': result.get('error') or 'Could not start recording'}), 503
            self.logger.info("Recording enabled via dashboard")
            return jsonify({'success': True, 'run_id': metadata['run_id']})

        @self.app.route('/api/collect/stop', methods=['POST'])
        def collect_stop():
            if self._is_hardware_locked('recording'):
                return _recording_locked_response()
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
            result = self.mqtt_client.set_image_sample_enable(False)
            if not result.get('success'):
                return jsonify({'success': False,
                                'error': result.get('error') or 'Could not stop recording'}), 503
            self.logger.info("Recording disabled via dashboard")
            return jsonify({'success': True})

        def _set_recording_paused(paused):
            # Allowed with a hardware recording switch too: the switch still
            # starts and stops the session, the screen only pauses it
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
            state = self.mqtt_client.get_state() or {}
            if paused and not state.get('image_sample_enable'):
                return jsonify({'success': False, 'error': 'Nothing is recording'}), 409
            result = self.mqtt_client.set_recording_paused(paused)
            if not result.get('success'):
                return jsonify({'success': False,
                                'error': result.get('error') or 'Could not reach the OWL'}), 503
            return jsonify({'success': True, 'paused': paused})

        @self.app.route('/api/collect/pause', methods=['POST'])
        def collect_pause():
            return _set_recording_paused(True)

        @self.app.route('/api/collect/resume', methods=['POST'])
        def collect_resume():
            return _set_recording_paused(False)

        # ------------------------------------------------------------------
        # End Session metadata routes
        # ------------------------------------------------------------------

        @self.app.route('/api/controller_config', methods=['GET'])
        def get_controller_config():
            """Get controller config - reads fresh from active config file."""
            try:
                # Read fresh from the active config file (not cached self.config)
                active_config = self._get_active_config_path()
                config_path = self._resolve_config_path(active_config)

                if os.path.exists(config_path):
                    config = configparser.ConfigParser()
                    config.read(config_path)
                    controller_type = config.get('Controller', 'controller_type', fallback='none').strip("'\" ").lower()
                    switch_purpose = config.get('Controller', 'switch_purpose', fallback='recording').strip("'\" ").lower()
                else:
                    controller_type = 'none'
                    switch_purpose = 'recording'

                # The switches that are actually wired up and read come from
                # the running OWL; switch_purpose stays the configured value
                # (the toggle shows what the next restart will use)
                controller_type = (self._running_owl_value(
                    'controller_type', ('none', 'ute', 'advanced')) or controller_type)
                return jsonify({
                    'controller_type': controller_type,
                    'hardware_active': controller_type not in ('none', ''),
                    'switch_purpose': switch_purpose
                })
            except Exception as e:
                self.logger.error(f"Error reading controller config: {e}")
                return jsonify({
                    'controller_type': 'none',
                    'hardware_active': False,
                    'switch_purpose': 'recording',
                    'error': str(e)
                })

        @self.app.route('/api/controller/switch_purpose', methods=['POST'])
        def set_switch_purpose():
            """Set the Ute controller switch purpose (recording or detection).
            Requires OWL restart to take effect."""
            try:
                data = request.get_json() or {}
                purpose = data.get('purpose', '').strip().lower()
                if purpose not in ('recording', 'detection'):
                    return jsonify({
                        'success': False,
                        'error': f'Invalid switch_purpose: {purpose}. Must be "recording" or "detection".'
                    }), 400

                if self._persist_config_change('Controller', 'switch_purpose', purpose) is False:
                    return jsonify({'success': False,
                                    'error': 'Could not save the switch purpose'}), 500
                return jsonify({
                    'success': True,
                    'message': f'Switch purpose set to {purpose}. Restart OWL to apply.'
                })
            except Exception as e:
                self.logger.error(f"Error setting switch_purpose: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/fan/set', methods=['POST'])
        def set_fan_mode():
            """Toggle fan between auto and 100% modes"""
            if self.rpi_version != 'rpi-5':
                return jsonify({'success': False, 'error': 'Not a Raspberry Pi 5'}), 403

            try:
                data = request.get_json() or {}
                new_mode = data.get('mode', 'auto').lower()

                if new_mode not in ['auto', '100']:
                    return jsonify({'success': False, 'error': 'Invalid fan mode specified'}), 400

                if new_mode == '100':
                    self._run_pinctrl('FAN_PWM', 'op', 'dl')
                    self.fan_state = '100'
                else:
                    self._run_pinctrl('FAN_PWM', 'a0')
                    self.fan_state = 'auto'

                self.logger.info(f"Fan mode toggled to: {new_mode}")
                return jsonify({'success': True, 'mode': new_mode, 'message': f'Fan set to {new_mode}'})

            except Exception as e:
                self.logger.error(f"Failed to toggle fan mode: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/get_errors', methods=['GET'])
        def get_errors():
            """Endpoint for the frontend to poll for new errors from owl.py."""
            if not self.mqtt_client:
                return jsonify([])

            errors = self.mqtt_client.get_and_clear_errors()
            return jsonify(errors)

        # =====================
        # AI Routes
        # =====================

        @self.app.route('/api/ai/set_model', methods=['POST'])
        def set_ai_model():
            """Set AI model via MQTT command."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                model = data.get('model', '')
                if not model:
                    return jsonify({'success': False, 'error': 'Model parameter required'}), 400
                result = self.mqtt_client._send_command('set_model', value=model)
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting AI model: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        # ---- Models on this OWL (same paths as networked) ----

        @self.app.route('/api/models/upload', methods=['POST'])
        def upload_model_here():
            """A .pt, a model zip (NCNN or Hailo), a .hef or a labels .json,
            straight into this OWL's models/. Refused over the model budget,
            below the recording floor, or for a Hailo build this chip can't
            run. The OWL lists it on its next heartbeat."""
            from werkzeug.utils import secure_filename
            from utils import model_catalog

            # Token-guarded like Install AI: it writes a file the OWL loads
            denied = self._check_device_token()
            if denied is not None:
                return denied
            f = request.files.get('file')
            if f is None or not f.filename:
                return jsonify({'success': False, 'error': 'No file provided'}), 400
            models_dir = home_dir('models')
            models_dir.mkdir(parents=True, exist_ok=True)
            ai = (self.mqtt_client.get_state() if self.mqtt_client else {}).get('ai') or {}
            budget_gb = (ai.get('model_storage') or {}).get('budget_mb', 0) / 1000 \
                or model_catalog.DEFAULT_STORAGE_GB
            floor_gb = 0
            try:
                config = configparser.ConfigParser()
                config.read(self._resolve_config_path(self._get_active_config_path()))
                floor_gb = config.getfloat('DataCollection', 'min_free_gb', fallback=0)
            except (configparser.Error, ValueError, OSError):
                pass
            accelerator = ai.get('accelerator') if ai.get('accelerator') in model_catalog.RUNNABLE else None
            tmp = models_dir / f'.upload-{uuid.uuid4().hex}'
            try:
                f.save(str(tmp))
                result = model_catalog.add_upload(models_dir, tmp, secure_filename(f.filename),
                                                  budget_gb, floor_gb, accelerator)
                return jsonify({'success': True, **result})
            except ValueError as e:
                return jsonify({'success': False, 'error': str(e)}), 400
            except Exception as e:
                self.logger.error(f"Error uploading model: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500
            finally:
                tmp.unlink(missing_ok=True)

        def _ai_model_command(action, needs_model=True):
            if action == 'delete_model':
                denied = self._check_device_token()
                if denied is not None:
                    return denied
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            data = request.get_json(silent=True) or {}
            value = {k: data[k] for k in ('model', 'run_on', 'request_id') if k in data}
            if needs_model and not value.get('model'):
                return jsonify({'success': False, 'error': 'model required'}), 400
            reason = _ai_model_refusal(action, value) if needs_model else None
            if reason:
                # The OWL applies the same check (and reports it in
                # model_action); saying it here gives the app an answer now
                return jsonify({'success': False, 'error': reason, 'refused': True,
                                'request_id': value.get('request_id')}), 400
            return jsonify(self.mqtt_client._send_command(action, **value))

        def _ai_model_refusal(action, value):
            """Why the OWL would refuse this set_run_on / delete_model, from
            the same models/ folder and the OWL's last state."""
            from utils import model_catalog
            from utils.mqtt_manager import model_path_in
            models_dir = home_dir('models')
            name = value.get('model')
            if model_path_in(str(models_dir), name) is None:
                return f'Not a model name: {name!r}'
            ai = (self.mqtt_client.get_state() or {}).get('ai') or {}
            if action == 'set_run_on':
                model = model_catalog.get(model_catalog.scan(models_dir), name)
                if model is None:
                    return f'{name} is not on this OWL'
                return model_catalog.run_on_refusal(model, value.get('run_on'), ai.get('accelerator'))
            running = next((m.get('name') for m in ai.get('models') or []
                            if isinstance(m, dict) and m.get('runs_on')), None)
            configured = None
            try:
                config = configparser.ConfigParser()
                config.read(self._resolve_config_path(self._get_active_config_path()))
                configured = model_catalog.locate(
                    config.get('GreenOnGreen', 'model_path', fallback='models'), home=home_dir())[1]
            except (configparser.Error, OSError):
                pass
            return model_catalog.delete_refusal(name, running, configured)

        @self.app.route('/api/ai/set_run_on', methods=['POST'])
        def ai_set_run_on():
            return _ai_model_command('set_run_on')

        @self.app.route('/api/ai/delete_model', methods=['POST'])
        def ai_delete_model():
            return _ai_model_command('delete_model')

        @self.app.route('/api/ai/retry_hailo', methods=['POST'])
        def ai_retry_hailo():
            return _ai_model_command('retry_hailo', needs_model=False)

        @self.app.route('/api/ai/set_detect_classes', methods=['POST'])
        def set_detect_classes():
            """Set detection classes via MQTT command."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                classes = data.get('classes', [])
                result = self.mqtt_client._send_command('set_detect_classes', value=classes)
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting detect classes: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/ai/set_map_classes', methods=['POST'])
        def set_map_classes():
            """Classes to record on the map, whether or not they are acted on."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            data = request.get_json(silent=True) or {}
            return jsonify(self.mqtt_client._send_command('set_map_classes',
                                                          value=data.get('classes', [])))

        # =====================
        # Config Slider Routes
        # =====================

        @self.app.route('/api/config/param', methods=['POST'])
        def set_config_param():
            """Set a GreenOnBrown parameter via MQTT command."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                # Widget buttons/selects send {action, ...} (OWLWidget.sendCommand),
                # as on the networked controller; they used to get a 400 here.
                action = data.pop('action', None)
                if action:
                    if action == 'set_sensitivity':
                        action, data = 'set_sensitivity_level', {'level': str(data.get('value', '')).lower()}
                    return jsonify(self.mqtt_client._send_command(action, **data))
                param = data.get('param', '')
                value = data.get('value')
                if not param or value is None:
                    return jsonify({'success': False, 'error': 'param and value required'}), 400
                section = data.get('section') or 'GreenOnBrown'
                if section != 'GreenOnBrown':
                    # Widget controls on other sections (toggles send 'true'/'false')
                    blocked = ConfigValidator.protected_pin_errors(
                        {section: {param: str(value)}}, self._device_protected_pins())
                    if blocked:
                        return jsonify({'success': False,
                                        'error': ConfigValidator.format_protected_pin_errors(blocked),
                                        'rejected': blocked}), 400
                    result = self.mqtt_client._send_command(
                        'set_config_section', section=section, params={param: str(value)})
                    self._persist_config_change(section, param, str(value))
                    return jsonify(result)
                # min_detection_area_percent is a small float (e.g. 0.0005);
                # int() would truncate it to 0 live AND persist "0".
                if param in FLOAT_CONFIG_PARAMS:
                    typed_value = float(value)
                else:
                    typed_value = int(value)
                result = self.mqtt_client._send_command('set_config', key=param, value=typed_value)
                self._persist_config_change('GreenOnBrown', param, str(typed_value))
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting config param: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/crop_buffer', methods=['POST'])
        def set_crop_buffer():
            """Set crop buffer via MQTT command."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                value = data.get('value')
                if value is None:
                    return jsonify({'success': False, 'error': 'value required'}), 400
                result = self.mqtt_client._send_command('set_crop_buffer', value=int(value))
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting crop buffer: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/section', methods=['POST'])
        def set_config_section():
            """Apply a whole config section live via MQTT and persist it.

            Used by the visual geometry editor to push crop edges ([Camera]) and
            the actuation band ([System]). The OWL re-derives geometry on receipt.
            """
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                section = data.get('section')
                params = data.get('params') or {}
                if not section or not params:
                    return jsonify({'success': False, 'error': 'section and params required'}), 400
                blocked = ConfigValidator.protected_pin_errors(
                    {section: params}, self._device_protected_pins())
                if blocked:
                    return jsonify({'success': False,
                                    'error': ConfigValidator.format_protected_pin_errors(blocked),
                                    'rejected': blocked}), 400
                # Live camera keys are clamped/validated with the same rule
                # the OWL applies, so what lands in the INI here is what the
                # camera runs AND what the next boot's validator accepts (a
                # raw awb_red_gain = 50 would keep owl.service from starting).
                rejected = {}
                if section == 'Camera':
                    clean = {}
                    for key, value in params.items():
                        try:
                            clean[key] = ConfigValidator.coerce_camera_live_value(key, value)
                        except KeyError:
                            clean[key] = value      # not a live camera key
                        except (ValueError, TypeError) as e:
                            rejected[key] = str(e)
                    params = clean
                    if not params:
                        return jsonify({'success': False,
                                        'error': '; '.join(rejected.values()),
                                        'rejected': rejected}), 400
                if section == 'Actuation':
                    # Nozzle distance, spray length, minimum speed: the same
                    # range the OWL applies, so the INI holds what it runs
                    clean = {}
                    for key, value in params.items():
                        if key not in GEOMETRY_LIMITS:
                            clean[key] = value
                            continue
                        try:
                            clean[key] = f'{clamp_geometry(key, value):g}'
                        except (ValueError, TypeError):
                            rejected[key] = 'Not a number'
                    params = clean
                    if not params:
                        return jsonify({'success': False,
                                        'error': '; '.join(rejected.values()),
                                        'rejected': rejected}), 400
                result = self.mqtt_client._send_command(
                    'set_config_section', section=section, params=params)
                if isinstance(result, dict) and not result.get('success', True):
                    # Not delivered: nothing is saved either, so the page
                    # and the running OWL cannot disagree. (It used to
                    # answer 200 and write the INI.)
                    self.logger.error(f"[{section}] change not sent: {result.get('error', 'unknown')}")
                    return jsonify(result), 503
                for key, value in params.items():
                    if self._persist_config_change(section, key, str(value)) is False:
                        rejected[key] = 'Not saved: outside the allowed range'
                payload = result if isinstance(result, dict) else {'success': True}
                if rejected:
                    payload = dict(payload, rejected=rejected)
                return jsonify(payload)
            except Exception as e:
                self.logger.error(f"Error setting config section: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/geometry', methods=['POST'])
        def set_geometry():
            """Apply mount geometry to the OWL. persist=true writes GEOMETRY.ini."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                params = data.get('params') or {}
                if not params:
                    return jsonify({'success': False, 'error': 'No geometry params'}), 400
                if data.get('persist'):
                    result = self.mqtt_client._send_command('save_geometry', params=params)
                else:
                    cam = {k: v for k, v in params.items() if k.startswith('crop_')}
                    sysp = {k: v for k, v in params.items() if k.startswith('actuation_')}
                    result = {'success': True}
                    for section, part in (('Camera', cam), ('System', sysp)):
                        if part:
                            sent = self.mqtt_client._send_command(
                                'set_config_section', section=section, params=part)
                            if isinstance(sent, dict) and not sent.get('success', True):
                                result = sent
                # An undelivered command was answered as applied
                if isinstance(result, dict) and not result.get('success', True):
                    self.logger.error(f"Geometry not sent: {result.get('error', 'unknown')}")
                    return jsonify(result), 503
                return jsonify(result if isinstance(result, dict) else {'success': True})
            except Exception as e:
                self.logger.error(f"Error setting geometry: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/preview-mode', methods=['POST'])
        def set_preview_mode():
            """Toggle the OWL preview stream between 'full' and 'cropped'."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                mode = (request.get_json() or {}).get('mode', 'cropped')
                result = self.mqtt_client._send_command('set_preview_mode', mode=mode)
                return jsonify(result if isinstance(result, dict) else {'success': True})
            except Exception as e:
                self.logger.error(f"Error setting preview mode: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/confidence', methods=['POST'])
        def set_confidence():
            """Set AI confidence via MQTT command."""
            if not self.mqtt_client:
                return jsonify({'success': False, 'error': 'MQTT not connected'}), 500
            try:
                data = request.get_json() or {}
                value = data.get('value')
                if value is None:
                    return jsonify({'success': False, 'error': 'value required'}), 400
                result = self.mqtt_client._send_command('set_greenongreen_param', key='confidence', value=float(value))
                self._persist_config_change('GreenOnGreen', 'confidence', str(float(value)))
                return jsonify(result)
            except Exception as e:
                self.logger.error(f"Error setting confidence: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        # =====================
        # Config Editor Routes
        # =====================

        # Default config and active config pointer
        DEFAULT_CONFIG = 'config/GENERAL_CONFIG.ini'
        ACTIVE_CONFIG_POINTER = 'config/active_config.txt'

        @self.app.route('/api/config', methods=['GET'])
        def get_config():
            """Get the current configuration file contents."""
            try:
                config = configparser.ConfigParser()
                config.optionxform = str  # Preserve case

                # Get the active config path
                active_config = self._get_active_config_path()
                config_path = self._resolve_config_path(active_config)

                if not config_path or not os.path.exists(config_path):
                    # Self-heal instead of a dead 'Config file not found'
                    # loop (e.g. a hand-deleted autosave with the pointer
                    # still targeting it).
                    config_path = self._heal_missing_active_config()
                    if not config_path or not os.path.exists(config_path):
                        return jsonify({'success': False, 'error': 'Config file not found'}), 404
                    active_config = self._get_active_config_path()

                config.read(config_path)
                # Merge device-resident mount geometry last so it wins, mirroring
                # owl.py's load order. Without this the geometry editor seeds from
                # defaults and a subsequent save clobbers GEOMETRY.ini.
                config.read(os.path.join(self._get_config_dir(), GEOMETRY_FILE))

                # Convert to nested dict for JSON
                config_dict = {}
                for section in config.sections():
                    config_dict[section] = {}
                    for key, value in config.items(section):
                        config_dict[section][key] = value
                # This route needs no sign-in
                config_dict = strip_unit_settings(config_dict, self._get_config_dir())

                # Get list of available configs
                available_configs = self._list_config_files()

                # Check if current is the default
                is_default = (active_config == DEFAULT_CONFIG)

                basename = os.path.basename(config_path)
                # Content diff, not "is it the autosave file" — the autosave
                # pointer persists across reboots and would always read unsaved
                unsaved, source = config_unsaved_state(config_path)
                return jsonify({
                    'success': True,
                    'config': config_dict,
                    'config_path': config_path,
                    'config_name': basename,
                    'config_unsaved': unsaved,
                    'config_source': source,
                    'active_config': active_config,
                    'is_default': is_default,
                    'available_configs': available_configs,
                    'default_config': DEFAULT_CONFIG
                })

            except Exception as e:
                self.logger.error(f"Error reading config: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config', methods=['POST'])
        def save_config():
            """Save configuration as a new file (never overwrites defaults)."""
            try:
                data = request.get_json()
                if not data or 'config' not in data:
                    return jsonify({'success': False, 'error': 'No config data provided'}), 400

                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                display_name = (data.get('name') or '').strip()
                notes = (data.get('notes') or '').strip()

                # Update-in-place: an explicit overwrite_filename targets an existing
                # file verbatim. Otherwise build <safe-name>_<timestamp>.ini.
                overwrite = (data.get('overwrite_filename') or '').strip()
                if overwrite:
                    safe_name = overwrite if overwrite.endswith('.ini') else overwrite + '.ini'
                    # Confine overwrite to config/ profiles: no traversal, no
                    # CONTROLLER.ini / GEOMETRY.ini / templates.
                    if config_profile_path(self._get_config_dir(), safe_name) is None:
                        return jsonify({'success': False, 'error': 'Invalid config filename'}), 400
                else:
                    safe_name = build_config_filename(display_name, data.get('filename'), timestamp)

                config_dir = self._get_config_dir()
                new_config_path = os.path.join(config_dir, safe_name)

                # Don't allow overwriting default/infrastructure configs
                protected_configs = ['GENERAL_CONFIG.ini', 'CONTROLLER.ini', GEOMETRY_FILE]
                if safe_name in protected_configs:
                    return jsonify({
                        'success': False,
                        'error': f'Cannot overwrite default config "{safe_name}". Please choose a different name.'
                    }), 400

                # Build config from data. Geometry is device-resident in
                # GEOMETRY.ini — strip it so named configs never carry/overwrite it.
                config = configparser.ConfigParser()
                config.optionxform = str  # Preserve case

                new_config = strip_geometry_keys(data['config'])
                # Legacy px min-area key never round-trips into new files
                new_config = strip_legacy_min_area(new_config)
                new_config = strip_unit_settings(new_config, self._get_config_dir())
                new_config.pop('Meta', None)  # never round-trip [Meta]; re-stamped below
                blocked = ConfigValidator.protected_pin_errors(
                    new_config, self._device_protected_pins())
                if blocked:
                    return jsonify({
                        'success': False,
                        'error': ConfigValidator.format_protected_pin_errors(blocked),
                        'rejected': blocked,
                    }), 400
                for section, options in new_config.items():
                    if not config.has_section(section):
                        config.add_section(section)
                    for key, value in options.items():
                        config.set(section, key, str(value))

                # Stamp human-readable metadata authoritatively. On an update-in-place
                # the existing name/notes/created are preserved when not resupplied.
                # Write the new config file (atomic — survives power loss
                # mid-write), one writer at a time
                with self._config_write_lock:
                    stamp_config_meta(config, display_name, notes,
                                      existing_path=new_config_path if overwrite else None)
                    atomic_write_config(new_config_path, config.write)

                self.logger.info(f"Config saved to new file: {new_config_path}")

                # Optionally set as active
                set_active = data.get('set_active', False)
                relative_path = f'config/{safe_name}'

                if set_active:
                    self._set_active_config(relative_path)
                    self._apply_config_to_owl()
                    self.logger.info(f"Set as active config: {relative_path}")

                return jsonify({
                    'success': True,
                    'message': f'Configuration saved as {safe_name}',
                    'filename': safe_name,
                    'config_path': new_config_path,
                    'relative_path': relative_path,
                    'is_active': set_active,
                    'restart_required': False
                })

            except Exception as e:
                self.logger.error(f"Error saving config: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/set-active', methods=['POST'])
        def set_active_config():
            """Set a config file as the active boot config."""
            try:
                data = request.get_json()
                config_name = data.get('config')

                if not config_name:
                    return jsonify({'success': False, 'error': 'No config specified'}), 400

                # Handle both relative and just filename
                full_path = config_profile_path(self._get_config_dir(), config_name)
                if full_path is None:
                    return jsonify({'success': False, 'error': f'Not a config profile: {config_name}'}), 400
                config_name = f'config/{os.path.basename(full_path)}'

                if not os.path.exists(full_path):
                    return jsonify({'success': False, 'error': f'Config file not found: {config_name}'}), 404

                self._set_active_config(config_name)
                self._apply_config_to_owl()

                return jsonify({
                    'success': True,
                    'message': f'Active config set to {config_name}',
                    'active_config': config_name,
                    'restart_required': False
                })

            except Exception as e:
                self.logger.error(f"Error setting active config: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/reset-default', methods=['POST'])
        def reset_to_default():
            """Reset to the default configuration."""
            try:
                config_dir = self._get_config_dir()
                pointer_path = os.path.join(config_dir, 'active_config.txt')

                # Remove the active config pointer to revert to default
                if os.path.exists(pointer_path):
                    os.remove(pointer_path)
                    self.logger.info("Removed active config pointer - reverting to default")

                self._reset_actuation()
                self._apply_config_to_owl()

                return jsonify({
                    'success': True,
                    'message': f'Reset to default config: {DEFAULT_CONFIG}',
                    'active_config': DEFAULT_CONFIG,
                    'restart_required': False
                })

            except Exception as e:
                self.logger.error(f"Error resetting to default: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/factory-reset', methods=['POST'])
        def factory_reset_settings():
            """Detection settings back to the shipped defaults (token-guarded;
            phone app Maintenance card). Removes the active-config pointer,
            the autosave working file, user-saved profiles, painted LUT
            profiles and custom sensitivity presets. Keeps GEOMETRY.ini,
            CONTROLLER.ini (network, token), models and recordings."""
            denied = self._check_device_token()
            if denied is not None:
                return denied
            try:
                removed = self._factory_reset_settings()
                self._reset_actuation()
                self._apply_config_to_owl()
                self.logger.warning(f"Factory reset of settings: {removed}")
                return jsonify({'success': True, 'removed': removed,
                                'active_config': DEFAULT_CONFIG})
            except Exception as e:
                self.logger.error(f"Factory reset failed: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/delete', methods=['POST'])
        def delete_config():
            """Delete a custom config file (cannot delete defaults)."""
            try:
                data = request.get_json()
                config_name = data.get('config')

                if not config_name:
                    return jsonify({'success': False, 'error': 'No config specified'}), 400

                # Don't allow deleting default/infrastructure configs
                protected_configs = ['GENERAL_CONFIG.ini', 'CONTROLLER.ini', GEOMETRY_FILE]
                basename = os.path.basename(config_name)

                if basename in protected_configs or basename.endswith('_TEMPLATE.ini'):
                    return jsonify({
                        'success': False,
                        'error': 'Cannot delete default configuration files'
                    }), 400

                full_path = config_profile_path(self._get_config_dir(), config_name)
                if full_path is None:
                    return jsonify({'success': False, 'error': 'Not a config profile'}), 400
                config_name = f'config/{os.path.basename(full_path)}'

                if not os.path.exists(full_path):
                    return jsonify({'success': False, 'error': 'Config file not found'}), 404

                # Check if this is the active config
                active_config = self._get_active_config_path()
                if config_name == active_config:
                    # Reset to default first - remove pointer file
                    config_dir = self._get_config_dir()
                    pointer_path = os.path.join(config_dir, 'active_config.txt')
                    if os.path.exists(pointer_path):
                        os.remove(pointer_path)

                os.remove(full_path)
                self.logger.info(f"Deleted config file: {full_path}")

                return jsonify({
                    'success': True,
                    'message': f'Deleted {basename}',
                    'was_active': (config_name == active_config)
                })

            except Exception as e:
                self.logger.error(f"Error deleting config: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/list', methods=['GET'])
        def list_configs():
            """List all available config files."""
            try:
                configs = self._list_config_files()
                active = self._get_active_config_path()

                return jsonify({
                    'success': True,
                    'configs': configs,
                    'active_config': active,
                    'default_config': DEFAULT_CONFIG
                })

            except Exception as e:
                self.logger.error(f"Error listing configs: {e}")
                return jsonify({'success': False, 'error': str(e)}), 500

        @self.app.route('/api/config/directories', methods=['GET'])
        def list_directories():
            """List available directories for save_directory selection."""
            try:
                directories = []

                # Check common mount points
                mount_points = ['/media/owl', '/media', '/mnt', '/home/owl']
                for mount in mount_points:
                    if os.path.exists(mount):
                        try:
                            for item in os.listdir(mount):
                                full_path = os.path.join(mount, item)
                                if os.path.isdir(full_path):
                                    directories.append(full_path)
                        except PermissionError:
                            continue

                return jsonify({'success': True, 'directories': sorted(set(directories))})

            except Exception as e:
                return jsonify({'success': False, 'error': str(e)}), 500

        # =====================
        # Widget Routes
        # =====================

        @self.app.route('/api/widgets')
        def list_widgets():
            """List all installed widgets."""
            if not hasattr(self, 'widget_manager') or self.widget_manager is None:
                return jsonify([])
            return jsonify(self.widget_manager.scan())

        @self.app.route('/api/widgets/<widget_id>/template')
        def widget_template(widget_id):
            """Return rendered HTML for a widget."""
            if not hasattr(self, 'widget_manager') or self.widget_manager is None:
                return 'Widget system not available', 404
            html = self.widget_manager.render(widget_id)
            if html is None:
                return 'Widget not found', 404
            return html, 200, {'Content-Type': 'text/html'}

        @self.app.route('/api/widgets/<widget_id>/script')
        def widget_script(widget_id):
            """Return IIFE-wrapped JS for a custom widget."""
            if not hasattr(self, 'widget_manager') or self.widget_manager is None:
                return 'Widget system not available', 404
            widget = self.widget_manager.get(widget_id)
            if widget is None or widget.get('type') != 'custom':
                return 'Not found', 404
            script_path = self.widget_manager.widgets_dir / widget_id / 'script.js'
            if not script_path.exists():
                return '', 200, {'Content-Type': 'application/javascript'}
            js = script_path.read_text()
            wrapped = f'(function(OWLWidget) {{\n{js}\n}})(window.OWLWidget);'
            return wrapped, 200, {'Content-Type': 'application/javascript'}

        @self.app.route('/api/widgets/<widget_id>/style')
        def widget_style(widget_id):
            """Return scoped CSS for a custom widget."""
            if not hasattr(self, 'widget_manager') or self.widget_manager is None:
                return 'Widget system not available', 404
            widget = self.widget_manager.get(widget_id)
            if widget is None or widget.get('type') != 'custom':
                return 'Not found', 404
            style_path = self.widget_manager.widgets_dir / widget_id / 'style.css'
            if not style_path.exists():
                return '', 200, {'Content-Type': 'text/css'}
            css = style_path.read_text()
            scoped = f'.widget-container[data-widget-id="{widget_id}"] {{\n{css}\n}}'
            return scoped, 200, {'Content-Type': 'text/css'}

        @self.app.route('/api/widgets/<widget_id>', methods=['DELETE'])
        def delete_widget(widget_id):
            """Delete an installed widget."""
            if not hasattr(self, 'widget_manager') or self.widget_manager is None:
                return jsonify({'error': 'Widget system not available'}), 500
            success, error = self.widget_manager.remove(widget_id)
            if success:
                return jsonify({'status': 'ok'})
            return jsonify({'error': error}), 404

        # ---- Agent API routes ----

        @self.app.route('/api/agent/connect', methods=['POST'])
        def agent_connect():
            """Validate API key and configure agent provider."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify({'error': 'Agent engine not available'}), 500
            data = request.get_json()
            if not data:
                return jsonify({'error': 'No JSON body'}), 400
            api_key = data.get('api_key', '').strip()
            provider = data.get('provider', 'anthropic').strip()
            if not api_key:
                return jsonify({'error': 'API key is required'}), 400
            try:
                valid = self.agent_engine.set_provider(api_key, provider)
                if valid:
                    status = self.agent_engine.get_status()
                    return jsonify({'status': 'connected', 'model': status.get('model')})
                return jsonify({'error': 'Invalid API key'}), 401
            except Exception as e:
                return jsonify({'error': str(e)}), 400

        @self.app.route('/api/agent/chat', methods=['POST'])
        def agent_chat():
            """Stream agent responses via SSE."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify({'error': 'Agent engine not available'}), 500
            data = request.get_json()
            if not data:
                return jsonify({'error': 'No JSON body'}), 400
            message = data.get('message', '').strip()
            images = data.get('images', [])
            session_id = data.get('session_id', 'default')
            if not message and not images:
                return jsonify({'error': 'Message or image is required'}), 400

            # Validate images
            if len(images) > 4:
                return jsonify({'error': 'Maximum 4 images per message'}), 400
            for img in images:
                if not isinstance(img, str) or len(img) > 1_400_000:
                    return jsonify({'error': 'Invalid or oversized image (max ~1MB)'}), 400

            # Build content array if images present
            if images:
                content = []
                for img_data in images:
                    content.append({
                        'type': 'image',
                        'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': img_data}
                    })
                if message:
                    content.append({'type': 'text', 'text': message})
                chat_input = content
            else:
                chat_input = message

            import json as json_mod

            def generate():
                try:
                    for chunk in self.agent_engine.chat(session_id, chat_input):
                        event_data = json_mod.dumps({
                            'type': chunk.type,
                            'data': chunk.data if not hasattr(chunk.data, '__dict__')
                                    else {'id': chunk.data.id, 'name': chunk.data.name,
                                          'arguments': chunk.data.arguments},
                        })
                        yield f"data: {event_data}\n\n"
                    # Send done event
                    session_info = self.agent_engine.get_session_info(session_id)
                    yield f"data: {json_mod.dumps({'type': 'done', 'data': session_info})}\n\n"
                except Exception as e:
                    self.logger.exception("Agent chat error")
                    yield f"data: {json_mod.dumps({'type': 'error', 'data': str(e)})}\n\n"

            return Response(generate(), mimetype='text/event-stream',
                            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

        @self.app.route('/api/agent/grab_frame')
        def agent_grab_frame():
            """Grab frame from local OWL, return as base64 for agent chat."""
            import base64 as b64mod
            try:
                with urllib.request.urlopen('http://127.0.0.1:8001/latest_frame.jpg', timeout=2) as resp:
                    b64 = b64mod.b64encode(resp.read()).decode('ascii')
                return jsonify({'image': b64})
            except Exception as e:
                self.logger.error(f"Grab frame error: {e}")
                return jsonify({'error': f'Could not grab frame: {e}'}), 502

        @self.app.route('/api/agent/status')
        def agent_status():
            """Return agent connection status and token usage."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify({'connected': False, 'provider': None, 'model': None})
            status = self.agent_engine.get_status()
            return jsonify(status)

        @self.app.route('/api/agent/sessions')
        def agent_sessions():
            """List saved agent sessions."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify([])
            return jsonify(self.agent_engine.list_sessions())

        @self.app.route('/api/agent/sessions/<session_id>')
        def agent_session_load(session_id):
            """Load a saved session with full message history."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify({'error': 'Agent engine not available'}), 500
            data = self.agent_engine.load_session(session_id)
            if data is None:
                return jsonify({'error': 'Session not found'}), 404
            return jsonify(data)

        @self.app.route('/api/agent/sessions/<session_id>', methods=['DELETE'])
        def agent_session_delete(session_id):
            """Delete a saved session."""
            if not hasattr(self, 'agent_engine') or self.agent_engine is None:
                return jsonify({'error': 'Agent engine not available'}), 500
            deleted = self.agent_engine.delete_session(session_id)
            if deleted:
                return jsonify({'status': 'deleted'})
            return jsonify({'error': 'Session not found'}), 404

        # Device-settings blueprint: network reconfig, passwords, power.
        # getattr-guarded: some test fixtures build the dashboard via
        # __new__ + setup_routes() without running __init__.
        if getattr(self, 'network_settings', None) is not None:
            self.app.register_blueprint(create_settings_blueprint(
                manager=self.network_settings,
                token_reader=self.token_reader,
                mqtt_getter=lambda: self.mqtt_client,
                logger=self.logger,
                controller_ini_path=self.controller_ini_path,
                owl_active_getter=lambda: self.get_owl_service_state().get('active', False),
                update_state_getter=lambda: (self.mqtt_client.get_state()
                                             if self.mqtt_client else {}),
                git_info_getter=lambda: {
                    'branch': self.version_info.get('git_branch'),
                    'commit': self.version_info.get('git_commit')},
            ))

        # Maps: the runs are written by owl.py, which has the log and is told
        # of a new view width; this only reads and exports them
        self.app.register_blueprint(create_map_blueprint(
            MapStore(home_dir('maps'), layout=lambda: read_layout(self._maps_ini())), self._maps_ini,
            guard=self._check_device_token, saved=self._send_view_width, logger=self.logger))

        # Save logs: POST builds a redacted bundle (device token, like the
        # other maintenance actions), GET serves it by ticket
        self.app.register_blueprint(support_bundle.create_support_blueprint(
            build=self._build_support_bundle, guard=self._check_device_token,
            logger=self.logger))

    def _maps_ini(self):
        return getattr(self, 'controller_ini_path', None) or home_dir('config', 'CONTROLLER.ini')

    def _send_view_width(self, layout):
        if self.mqtt_client and layout['view']:
            self.mqtt_client._send_command('set_view_width', value=layout['view'])

    def _build_support_bundle(self, app_report):
        """(filename, zip bytes, support email, email subject) for Save logs."""
        label = get_device_serial() or socket.gethostname()
        try:
            profile = self._resolve_config_path(self._get_active_config_path())
        except Exception:
            profile = None
        state = self.mqtt_client.get_state() if self.mqtt_client else {}
        filename, data = support_bundle.build_bundle(
            label=label, units=support_bundle.OWL_UNITS,
            version_info=getattr(self, 'version_info', None) or self._read_version_info(),
            stats={'system': self.get_system_stats(), 'owl_state': state},
            controller_ini_path=self.controller_ini_path, profile_path=profile,
            log_files=support_bundle.owl_log_files(), app_report=app_report)
        subject = f"OWL logs {label} {datetime.now().strftime('%d %b %Y')}"
        return (filename, data, support_bundle.support_email(self.controller_ini_path),
                subject)

    def _get_active_config_path(self):
        """Get the active config path from pointer file, or default."""
        # One place: the OWL home's config folder (utils/paths.py). It used
        # to look in three folders relative to this file.
        pointer_locations = [str(home_dir('config', 'active_config.txt'))]

        for pointer_path in pointer_locations:
            if os.path.exists(pointer_path):
                try:
                    with open(pointer_path, 'r') as f:
                        active = f.read().strip()
                    if active and config_profile_path(self._get_config_dir(), active):
                        return active
                    if active:
                        self.logger.warning(f"active_config.txt names {active!r}, which is "
                                            f"not a detection profile; using the default")
                except Exception as e:
                    self.logger.warning(f"Could not read active config pointer: {e}")

        # Return default - will be resolved by _resolve_config_path
        return 'config/GENERAL_CONFIG.ini'

    def _running_owl_value(self, key, valid):
        """What the running OWL reports for key (controller_type /
        switch_purpose), or None when it is not reporting. The INI can differ
        from what is running (both need a restart to change), and the locks
        must follow the switches that are actually wired up and read."""
        client = getattr(self, 'mqtt_client', None)
        if client is None:
            return None
        try:
            state = client.get_state() or {}
        except Exception:
            return None
        value = state.get(key)
        if state.get('owl_running') and isinstance(value, str) and value.lower() in valid:
            return value.lower()
        return None

    def _get_controller_type(self):
        """The running OWL's controller_type, else the active config file's."""
        running = self._running_owl_value('controller_type', ('none', 'ute', 'advanced'))
        if running is not None:
            return running
        try:
            active_config = self._get_active_config_path()
            config_path = self._resolve_config_path(active_config)

            if os.path.exists(config_path):
                config = configparser.ConfigParser()
                config.read(config_path)
                return config.get('Controller', 'controller_type', fallback='none').strip("'\" ").lower()
        except Exception as e:
            self.logger.warning(f"Could not read controller_type: {e}")

        return 'none'

    def _get_switch_purpose(self):
        """The running OWL's switch_purpose, else the active config file's."""
        running = self._running_owl_value('switch_purpose', ('recording', 'detection'))
        if running is not None:
            return running
        try:
            active_config = self._get_active_config_path()
            config_path = self._resolve_config_path(active_config)

            if os.path.exists(config_path):
                config = configparser.ConfigParser()
                config.read(config_path)
                return config.get('Controller', 'switch_purpose', fallback='recording').strip("'\" ").lower()
        except Exception as e:
            self.logger.warning(f"Could not read switch_purpose: {e}")

        return 'recording'

    def _is_hardware_locked(self, control):
        """Is this control owned by the running OWL's wired switch panel?

        UTE: its one switch owns 'recording' when switch_purpose is recording.
        Advanced: 'recording' and 'sensitivity'.
        Spraying ('detection') is never locked here: the OWL arbitrates (a
        switch set to off wins) and says why it refuses. Nozzles, tracking,
        fan: never locked.
        """
        if control == 'detection':
            return False
        controller_type = self._get_controller_type()
        if controller_type in ('none', ''):
            return False

        if controller_type == 'ute':
            return control == self._get_switch_purpose()
        elif controller_type == 'advanced':
            return control in ('recording', 'sensitivity')

        return False

    def _get_save_directory(self):
        """Get the runtime save_directory from MQTT state (preferred) or config (fallback).

        The MQTT state has the actual resolved path from owl.py's DirectorySetup,
        which may differ from the config value if the USB drive mounted at a
        different path or a local fallback was used.
        """
        # Try MQTT state first — this has the actual runtime path
        if self.mqtt_client:
            state = self.mqtt_client.get_state()
            mqtt_dir = state.get('save_directory', '')
            if mqtt_dir and os.path.isdir(mqtt_dir):
                return mqtt_dir

        # Fallback: read from config file
        try:
            active_config = self._get_active_config_path()
            config_path = self._resolve_config_path(active_config)

            if os.path.exists(config_path):
                config = configparser.ConfigParser()
                config.read(config_path)
                config_dir = config.get('DataCollection', 'save_directory', fallback=None)
                if config_dir:
                    # Resolve relative paths against project root (where owl.py lives),
                    # not the standalone directory
                    if not os.path.isabs(config_dir):
                        project_root = os.path.normpath(
                            os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..'))
                        config_dir = os.path.join(project_root, config_dir)
                    if os.path.isdir(config_dir):
                        return os.path.abspath(config_dir)
        except Exception as e:
            self.logger.warning(f"Could not read save_directory: {e}")

        return None

    def _resolve_config_path(self, relative_path):
        """Resolve a relative config path to absolute."""
        # 'config/NAME.ini' under the OWL home (utils/paths.py); an absolute
        # path is used as given
        possible_paths = [str(home_dir() / relative_path)]

        for path in possible_paths:
            normalized = os.path.normpath(path)
            if os.path.exists(normalized):
                return normalized

        # Return first option even if doesn't exist (for error reporting)
        return os.path.normpath(possible_paths[0])

    def _get_config_dir(self):
        """Find the config directory."""
        possible_dirs = [str(home_dir('config'))]

        for config_dir in possible_dirs:
            normalized = os.path.normpath(config_dir)
            if os.path.exists(normalized) and os.path.isdir(normalized):
                return normalized

        return os.path.normpath(possible_dirs[0])

    def _heal_missing_active_config(self):
        """The active pointer targets a file that no longer exists (e.g. a
        hand-deleted autosave). Re-seed the working copy from
        GENERAL_CONFIG.ini and repoint the active config at it, so the
        dashboard never sits in a dead 'Config file not found' loop.
        Returns the healed config path (or None if healing failed)."""
        try:
            config_dir = self._get_config_dir()
            missing = os.path.basename(self._get_active_config_path())
            seeded = seed_autosave(
                config_dir, os.path.join(config_dir, 'GENERAL_CONFIG.ini'))
            if not os.path.exists(seeded):
                return None
            self._set_active_config(
                f'config/{os.path.basename(seeded)}', seed=False)
            self.logger.warning(
                f"Active config '{missing}' was missing - re-seeded "
                f"{os.path.basename(seeded)} from GENERAL_CONFIG.ini")
            return seeded
        except Exception as e:
            self.logger.error(f"Could not heal missing active config: {e}")
            return None

    def _set_active_config(self, config_path, seed=True):
        """Set the active config by writing to pointer file.

        Loading a config also re-seeds the autosave working file from it
        (Word-doc model — presets stay frozen; the working copy mirrors
        what was loaded and absorbs subsequent live changes)."""
        config_dir = self._get_config_dir()
        pointer_path = os.path.join(config_dir, 'active_config.txt')

        # Atomic: a plain rewrite truncates first, and a reader in that gap
        # (owl.py at boot, a dashboard request) sees no active config
        atomic_write_config(pointer_path, lambda f: f.write(config_path))

        if seed:
            seed_autosave(config_dir,
                          os.path.join(config_dir, os.path.basename(config_path)))

        self.logger.info(f"Active config set to: {config_path}")

    def _list_config_files(self):
        """List all .ini config files."""
        config_dir = self._get_config_dir()

        configs = []
        if os.path.exists(config_dir):
            for f in os.listdir(config_dir):
                # Skip CONTROLLER.ini, GEOMETRY.ini and *_TEMPLATE.ini: not selectable configs.
                if config_profile_path(config_dir, f):
                    full_path = os.path.join(config_dir, f)
                    stat = os.stat(full_path)

                    # Determine if it's a default config
                    is_default = f in ['GENERAL_CONFIG.ini', 'CONTROLLER.ini']

                    meta = parse_config_meta(full_path)
                    configs.append({
                        'name': f,
                        'path': f'config/{f}',
                        'size': stat.st_size,
                        'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        'is_default': is_default,
                        'display_name': meta.get('display_name', ''),
                        'notes': meta.get('notes', ''),
                        'created': meta.get('created', ''),
                    })

        # Sort: defaults first, then by modified date descending
        configs.sort(key=lambda x: (not x['is_default'], x['modified']), reverse=True)
        configs.sort(key=lambda x: x['is_default'], reverse=True)

        return configs

    def _persist_algorithm_when_running(self, algorithm):
        """Save [System] algorithm once the OWL reports it running.

        The OWL can fail to load a detector (AI without ultralytics, a
        missing model or painted profile). Saving at request time is how
        owl-1 came back from a restart with gog in its config and no
        detection. The OWL's state says what runs ('algorithm') and what is
        still loading ('algorithm_pending'), so this waits in the background
        for the requested algorithm with nothing pending. A newer request
        replaces the wait; a failed load or a timeout saves nothing, so the
        file keeps the last mode that worked.
        """
        self._algorithm_request = algorithm

        def wait():
            deadline = time.monotonic() + ALGORITHM_CONFIRM_TIMEOUT_S
            while time.monotonic() < deadline and self._algorithm_request == algorithm:
                state = self.mqtt_client.get_state()
                if state.get('algorithm') == algorithm and not state.get('algorithm_pending'):
                    self._persist_config_change('System', 'algorithm', algorithm)
                    return
                time.sleep(ALGORITHM_CONFIRM_POLL_S)
            if self._algorithm_request == algorithm:
                self.logger.warning(f"Algorithm '{algorithm}' not confirmed running; "
                                    f"config left unchanged")

        threading.Thread(target=wait, daemon=True, name='algorithm-confirm').start()

    def _apply_lut_profile(self, name, sensitivity):
        """Make a painted profile the live detector: set profile + sensitivity,
        switch the algorithm to 'lut', and persist all three."""
        self.mqtt_client._send_command('set_lut_profile', name=name)
        self.mqtt_client._send_command('set_lut_sensitivity', value=sensitivity)
        self.mqtt_client._send_command('set_algorithm', value='lut')
        self._persist_config_change('GreenOnBrown', 'lut_profile', name)
        self._persist_config_change('GreenOnBrown', 'lut_sensitivity', str(sensitivity))
        # Saved at once (unlike /api/algorithm/set): the profile is on this
        # unit, and a lut that fails to load at startup falls back to exhsv
        # with algorithm_error set.
        self._persist_config_change('System', 'algorithm', 'lut')

    def _read_controller_ini(self):
        """CONTROLLER.ini read fresh ([Collect] presets, last choices and
        language are hand-editable and saved by the record form)."""
        cfg = configparser.ConfigParser()
        try:
            cfg.read(self.controller_ini_path)
        except configparser.Error as e:
            self.logger.warning(f"CONTROLLER.ini could not be parsed: {e}")
        return cfg

    def _capture_settings(self):
        """Capture settings from the active config ([DataCollection] +
        [Camera] max_gain), with owl.py's fallbacks for blank keys."""
        cfg = configparser.ConfigParser()
        try:
            cfg.read(self._resolve_config_path(self._get_active_config_path()))
        except configparser.Error as e:
            self.logger.warning(f"Active config could not be parsed: {e}")

        def lookup(key):
            section = 'Camera' if key == 'max_gain' else 'DataCollection'
            return cfg.get(section, key, fallback='') if cfg.has_section(section) else ''
        return capture_settings_from(lookup, OWL_CAPTURE_DEFAULTS)

    def _persist_config_change(self, section, key, value):
        """Persist a single config parameter change to the active config file.
        If the active config is a protected default, saves as a new file and sets it active.

        Serialised (8 gunicorn threads each did read-modify-write of the same
        file, so two quick changes lost one), and validated with the same
        rules the OWL's config load applies: a value the OWL would refuse is
        not written, or the next boot would fail on it. False when refused.
        """
        ok, why = ConfigValidator.validate_value(key, str(value), set())
        if not ok:
            self.logger.warning(f"Not saving [{section}] {key}={value}: {why}")
            return False
        if key in ('actuation_duration', 'delay'):
            try:
                duration, delay = ConfigValidator.clamp_actuation(
                    float(value) if key == 'actuation_duration' else ConfigValidator.MIN_ACTUATION_DURATION,
                    float(value) if key == 'delay' else 0.0)
                value = duration if key == 'actuation_duration' else delay
            except (TypeError, ValueError):
                self.logger.warning(f"Not saving [{section}] {key}={value}: not a number")
                return False
        with self._config_write_lock:
            if section in ('Actuation', 'System'):
                try:
                    save_actuation(os.path.dirname(self.controller_ini_path), section, {key: value})
                except OSError as e:
                    self.logger.error(f"Could not save [{section}] {key}: {e}")
                    return False
                if section == 'Actuation':
                    return True
            return self._persist_config_change_locked(section, key, value)

    def _persist_config_change_locked(self, section, key, value):
        try:
            active_config = self._get_active_config_path()
            config_path = self._resolve_config_path(active_config)

            if not os.path.exists(config_path):
                config_path = self._heal_missing_active_config()
                if not config_path:
                    self.logger.warning("Config file not found for persistence and healing failed")
                    return False

            config = configparser.ConfigParser()
            config.optionxform = str
            config.read(config_path)

            if not config.has_section(section):
                config.add_section(section)
            config.set(section, key, str(value))

            # Migration: once the canonical percent key carries a value, the
            # legacy px key is dropped from the file
            if key == 'min_detection_area_percent':
                try:
                    if float(value) > 0:
                        config.remove_option(section, 'min_detection_area')
                except (TypeError, ValueError):
                    pass

            basename = os.path.basename(config_path)

            if basename != AUTOSAVE_CONFIG:
                # Frozen-preset model: templates AND named presets stay
                # untouched — live changes divert to the single autosave
                # working file, overwritten in place
                config_dir = self._get_config_dir()
                new_path = os.path.join(config_dir, AUTOSAVE_CONFIG)

                # Record which file the working copy derives from
                if not config.has_section('Meta'):
                    config.add_section('Meta')
                config.set('Meta', 'source', basename)

                atomic_write_config(new_path, config.write)

                self._set_active_config(f'config/{AUTOSAVE_CONFIG}', seed=False)
                self.logger.info(
                    f"Unsaved change to {basename}; written to {AUTOSAVE_CONFIG}")
            else:
                atomic_write_config(config_path, config.write)
                self.logger.info(f"Config updated: {basename} [{section}] {key}={value}")
            return True

        except Exception as e:
            self.logger.error(f"Error persisting config change [{section}].{key}: {e}")
            return False

    def _apply_config_to_owl(self):
        """Read the active config file and push detection parameters to owl.py via MQTT.

        Called after config switch, reset, or save-as-active so that owl.py's runtime
        state matches the new config without requiring a restart.
        """
        if not self.mqtt_client:
            return

        try:
            active_config = self._get_active_config_path()
            config_path = self._resolve_config_path(active_config)
            if not os.path.exists(config_path):
                self.logger.warning(f"Cannot apply config; file not found: {config_path}")
                return

            config = configparser.ConfigParser()
            config.read(config_path)

            # Push algorithm
            algorithm = config.get('System', 'algorithm', fallback=None)
            if algorithm:
                self.mqtt_client._send_command('set_algorithm', value=algorithm)

            # Push GreenOnBrown params (legacy px min-area first so the
            # canonical percent key, pushed after, wins when both exist)
            gob_params = [
                'exg_min', 'exg_max', 'hue_min', 'hue_max',
                'saturation_min', 'saturation_max',
                'brightness_min', 'brightness_max',
                'min_detection_area'
            ]
            for param in gob_params:
                val = config.get('GreenOnBrown', param, fallback=None)
                if val is not None:
                    try:
                        self.mqtt_client._send_command('set_config', key=param, value=int(val))
                    except (ValueError, TypeError):
                        pass

            pct = config.get('GreenOnBrown', 'min_detection_area_percent', fallback=None)
            if pct is not None:
                try:
                    self.mqtt_client._send_command(
                        'set_config', key='min_detection_area_percent', value=float(pct))
                except (ValueError, TypeError):
                    pass

            # Push GreenOnGreen confidence
            confidence = config.get('GreenOnGreen', 'confidence', fallback=None)
            if confidence is not None:
                try:
                    self.mqtt_client._send_command(
                        'set_greenongreen_param', key='confidence', value=float(confidence))
                except (ValueError, TypeError):
                    pass

            # Push live camera controls (WB + exposure) as one Camera section
            # command — hot-applied by mqtt_manager's CAMERA_LIVE_KEYS branch.
            cam_params = {}
            awb_mode = config.get('Camera', 'awb_mode', fallback=None)
            if awb_mode is not None:
                cam_params['awb_mode'] = awb_mode.strip().lower()
            for key in ('awb_red_gain', 'awb_blue_gain'):
                val = config.get('Camera', key, fallback=None)
                if val is not None:
                    try:
                        cam_params[key] = float(val)
                    except (ValueError, TypeError):
                        pass
            exp = config.get('Camera', 'exp_compensation', fallback=None)
            if exp is not None:
                try:
                    cam_params['exp_compensation'] = int(float(exp))
                except (ValueError, TypeError):
                    pass
            if cam_params:
                self.mqtt_client._send_command(
                    'set_config_section', section='Camera', params=cam_params)

            self.logger.info(f"Applied config to OWL: {os.path.basename(config_path)}")

        except Exception as e:
            self.logger.error(f"Error applying config to OWL: {e}")

    def _check_restart_required(self, changed_sections):
        """Check if changed sections require a service restart."""
        restart_sections = {'Controller'}
        return bool(set(changed_sections) & restart_sections)

    def get_system_stats(self):
        """
        Get system statistics with robust, component-level error handling.
        This function is designed to always return a complete dictionary, even if some
        underlying system commands fail.
        """
        # 1. Start with a default dictionary. This guarantees that the frontend
        #    will always receive all the keys it expects, preventing JavaScript errors.
        stats = {
            'cpu_percent': 0,
            'cpu_temp': 0,
            'memory_percent': 0,
            'memory_used': 0,
            'memory_total': 0,
            'disk_percent': 0,
            'disk_used': 0,
            'disk_total': 0,
            'usb_devices': [],
            'fan_status': {'is_rpi5': False, 'mode': 'unavailable', 'rpm': 0},
            'owl_running': False,
            # SSH switch (3.30): True, False, or None where it cannot be told
            'ssh_enabled': ssh_enabled(),
            # Debian security updates that install at the next start (3.30,
            # factory units; 0 on a self-built OWL)
            'os_updates_pending': software_update.os_updates_status()['pending'],
            'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }

        try:
            service_state = self.get_owl_service_state()
            stats['owl_running'] = service_state['active']

            if self.rpi_version == 'rpi-5':
                stats['fan_status']['is_rpi5'] = True
                stats['fan_status']['mode'] = self.fan_state

                try:
                    rpm_files = glob.glob('/sys/devices/platform/cooling_fan/hwmon/*/fan1_input')

                    if rpm_files:
                        try:
                            with open(rpm_files[0], 'r') as f:
                                stats['fan_status']['rpm'] = int(f.read().strip())
                        except (IOError, ValueError) as e:
                            self.logger.warning(f"Could not read fan RPM: {e}")
                            stats['fan_status']['rpm'] = 0
                    else:
                        stats['fan_status']['rpm'] = 0

                except Exception as e:
                    self.logger.warning(f"Could not determine full fan state: {e}")

            cpu_percent = psutil.cpu_percent(interval=0.1)
            memory = psutil.virtual_memory()
            disk = psutil.disk_usage('/')

            stats.update({
                'cpu_percent': round(cpu_percent, 1),
                'memory_percent': round(memory.percent, 1),
                'memory_used': round(memory.used / (1024 ** 3), 1),
                'memory_total': round(memory.total / (1024 ** 3), 1),
                'disk_percent': round(disk.percent, 1),
                'disk_used': round(disk.used / (1024 ** 3), 1),
                'disk_total': round(disk.total / (1024 ** 3), 1),
            })

            if self.vcgencmd_path:
                try:
                    result = subprocess.run([self.vcgencmd_path, 'measure_temp'], capture_output=True, text=True,
                                            timeout=2)
                    if result.returncode == 0:
                        stats['cpu_temp'] = round(float(result.stdout.replace('temp=', '').replace("'C\n", '')), 1)

                except Exception as e:
                    self.logger.debug(f"Temp. retrieval error: {e}")

            # USB devices (skipped silently when lsusb is absent — warned once at startup).
            # Both calls are time-boxed: the app polls every 2 s and a hung
            # lsusb (USB drive dropping off the bus) held a gunicorn thread
            # each time until all 8 were gone and every route stopped answering.
            usb_devices = []
            if self.lsusb_path:
                try:
                    result = subprocess.run([self.lsusb_path], capture_output=True, text=True, timeout=2)
                    if result.returncode == 0:
                        for line in result.stdout.split('\n'):
                            if 'Camera' in line or 'Webcam' in line:
                                usb_devices.append(line.strip())

                except Exception as e:
                    self.logger.debug(f"USB devices retrieval error: {e}")
            stats['usb_devices'] = usb_devices

        except Exception as e:
            self.logger.error(f"A critical error occurred while getting system stats: {e}")
            return stats

        mqtt_state = self.mqtt_client.get_state() if self.mqtt_client else {}
        # Software version for the app's Maintenance card (additive fields;
        # getattr-guarded for fixtures built without __init__)
        stats.update(getattr(self, 'version_info', None) or self._read_version_info())
        stats.update({
            # Checked by the OWL phone app on first contact (see version.py)
            'contract_version': APP_CONTRACT_VERSION,
            'detection_enable': mqtt_state.get('detection_enable', False),
            'image_sample_enable': mqtt_state.get('image_sample_enable', False),
            'storage_available': mqtt_state.get('storage_available', True),
            # Internal (eMMC) storage fields — additive, contract 1
            'storage_location': mqtt_state.get('storage_location', 'usb'),
            'storage_free_mb': mqtt_state.get('storage_free_mb'),
            'storage_warning': mqtt_state.get('storage_warning', 'ok'),
            'image_quota_gb': mqtt_state.get('image_quota_gb', 12),
            # Where recording lands / why it was refused — additive fields
            'recording_location': mqtt_state.get('recording_location'),
            'storage_fallback': mqtt_state.get('storage_fallback', False),
            'recording_blocked_reason': mqtt_state.get('recording_blocked_reason'),
            'sensitivity_level': mqtt_state.get('sensitivity_level', 'high'),
            'stream_active': mqtt_state.get('stream_active', False),
            # Live white balance + one-tap calibration progress (additive,
            # v3.14): the app feature-detects on awb_calibration presence
            'camera': mqtt_state.get('camera'),
            'awb_calibration': mqtt_state.get('awb_calibration'),
            # Comma-separated keys changed live that need a service restart
            # (mqtt_manager RESTART_REQUIRED_KEYS). The phone app toggles
            # its restart pill from this; it was never forwarded before.
            'restart_required': mqtt_state.get('restart_required', ''),
            'weed_detect_indicator': self.mqtt_client.get_weed_detect_indicator() if self.mqtt_client else False,
            'image_write_indicator': self.mqtt_client.get_image_write_indicator() if self.mqtt_client else False
        })

        return stats

    def _reset_actuation(self):
        """Output timing and distance back to a new OWL's, on disk and live.
        CONTROLLER.ini holds them, so no profile brings them back."""
        with self._config_write_lock:
            reset_actuation(os.path.dirname(self.controller_ini_path))
        if self.mqtt_client:
            timing = {k: str(ACTUATION_DEFAULTS[k]) for k in ('actuation_duration', 'delay')}
            self.mqtt_client._send_command('set_config_section', section='System', params=timing)
            self.mqtt_client._send_command('set_config_section', section='Actuation', params={
                'offset_cm': '', 'actuation_length_cm': str(ACTUATION_DEFAULTS['actuation_length_cm']),
                'min_speed_kmh': str(ActuationCalculator.MIN_SPEED)})

    def _factory_reset_settings(self):
        """Delete user-created detection state; keep hardware and network
        files. Returns what was removed (the app toasts it).

        Removed: active-config pointer, the autosave working file, every
        user-saved profile .ini, painted LUT profiles, custom sensitivity
        presets (owl.py owns those; deleted via MQTT).
        Kept: GENERAL_CONFIG.ini, GEOMETRY.ini, CONTROLLER.ini, templates,
        models, recordings.
        """
        from utils.sensitivity_manager import PROTECTED_CONFIGS

        config_dir = self._get_config_dir()
        removed = {'pointer': False, 'autosave': False, 'configs': [],
                   'lut_profiles': [], 'presets': []}

        pointer = os.path.join(config_dir, 'active_config.txt')
        if os.path.exists(pointer):
            os.remove(pointer)
            removed['pointer'] = True

        for name in sorted(os.listdir(config_dir)):
            if not name.endswith('.ini'):
                continue
            if (name in PROTECTED_CONFIGS or name.endswith('_TEMPLATE.ini')
                    or name == 'DESKTOP_TEST.ini'):
                continue
            os.remove(os.path.join(config_dir, name))
            if name == AUTOSAVE_CONFIG:
                removed['autosave'] = True
            else:
                removed['configs'].append(name)

        lut = getattr(self, 'lut_profile_manager', None)
        if lut is not None:
            for profile in lut.list_profiles():
                if profile.get('is_builtin'):
                    continue
                try:
                    lut.delete(profile['name'])
                    removed['lut_profiles'].append(profile['name'])
                except Exception as e:
                    self.logger.warning(f"Factory reset: LUT profile "
                                        f"{profile['name']} not deleted: {e}")

        if self.mqtt_client:
            state = self.mqtt_client.get_state() or {}
            for preset in state.get('sensitivity_presets') or []:
                if preset.get('is_builtin'):
                    continue
                result = self.mqtt_client._send_command(
                    'delete_sensitivity_preset', name=preset['name'])
                if not isinstance(result, dict) or result.get('success', True):
                    removed['presets'].append(preset['name'])
        return removed

    @staticmethod
    def _read_version_info():
        """{'version', 'git_branch', 'git_commit'} — never raises (git or
        version.py may be missing on a dev box)."""
        info = {'version': None, 'git_branch': None, 'git_commit': None}
        try:
            from version import VERSION, SystemInfo
            info['version'] = str(VERSION)
            git = SystemInfo.get_git_info() or {}
            info['git_branch'] = git.get('branch')
            info['git_commit'] = git.get('commit')
        except Exception:
            pass
        return info

    @staticmethod
    def _sudo_runner(argv, timeout=30):
        """subprocess.run-compatible runner prefixing sudo -n, injected into
        NetworkManager (the dashboard runs as a non-root gunicorn worker)."""
        return subprocess.run(['/usr/bin/sudo', '-n'] + list(argv),
                              capture_output=True, text=True, timeout=timeout)

    def _check_device_token(self):
        """Return a 403 response when the request lacks the device token, or
        no token can be read; None when the request may proceed."""
        return check_device_token(getattr(self, 'token_reader', None))

    def _ntp_synchronized(self):
        """True when systemd-timesyncd reports an active NTP sync (no sudo
        needed for `timedatectl show`). False on any failure — a unit that
        can't answer is treated as unsynced so phone time can step it."""
        tdc_bin = shutil.which('timedatectl')
        if not tdc_bin:
            return False
        try:
            proc = subprocess.run([tdc_bin, 'show', '-p', 'NTPSynchronized', '--value'],
                                  capture_output=True, text=True, timeout=5)
            return proc.returncode == 0 and proc.stdout.strip() == 'yes'
        except Exception:
            return False

    def _current_timezone(self):
        """System timezone name (e.g. 'Australia/Perth'), or '' if unknown."""
        try:
            return Path('/etc/timezone').read_text().strip()
        except OSError:
            return ''

    def _run_pinctrl(self, *args):
        cmd = ['/usr/bin/sudo', '-n', '/usr/bin/pinctrl', *args]
        res = subprocess.run(cmd, capture_output=True, text=True)

        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            raise RuntimeError(f"pinctrl {' '.join(args)} failed: {err}")

        return res.stdout

    def _get_systemctl_path(self):
        """Find the absolute path to the systemctl executable for reliability."""
        path = shutil.which("systemctl")
        if path:
            return path
        if os.path.exists("/usr/bin/systemctl"):
            return "/usr/bin/systemctl"
        if os.path.exists("/bin/systemctl"):
            return "/bin/systemctl"
        return "systemctl"

    def _run_systemctl_command(self, args, needs_sudo=False):
        """A robust wrapper for running systemctl commands."""
        systemctl_path = self._get_systemctl_path()
        if not os.path.exists(systemctl_path):
            raise FileNotFoundError("systemctl executable not found")

        cmd = [systemctl_path] + args
        if needs_sudo:
            cmd.insert(0, 'sudo')

        return subprocess.run(cmd, capture_output=True, text=True, timeout=5)

    def stop(self):
        """Stop the dashboard"""
        if self.mqtt_client:
            self.mqtt_client.stop()


# Create the dashboard instance
dashboard = OWLDashboard()
app = dashboard.app

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description='OWL Dashboard Server')
    parser.add_argument('--port', type=int, default=8000, help='Port to run the server on')
    parser.add_argument('--debug', action='store_true', help='Run in debug mode')
    args = parser.parse_args()

    app.run(host='0.0.0.0', port=args.port, debug=args.debug)