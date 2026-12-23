#!/usr/bin/env python3
"""
OWL Central Controller - Ghost OWL Fix
Key improvements:
1. Reduced TTL from 15s to 8s
2. More aggressive offline marking (5s timeout)
3. Last Will & Testament support
4. Better state cleanup
"""

import sys
import os

sys.path.append(os.path.join(os.path.dirname(__file__), '..', '..'))

from collections import deque
import queue
from flask import Flask, render_template, jsonify, request, Response, stream_with_context, send_from_directory, send_file
import urllib3
import paho.mqtt.client as mqtt
import json
import re
import threading
import time
import logging
import configparser
import hashlib
import secrets
import shutil
import socket
import io
import subprocess
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
import requests
from werkzeug.utils import secure_filename

from utils.config_manager import (
    build_config_filename, parse_config_meta, strip_geometry_keys, GEOMETRY_FILE,
    stamp_config_meta, atomic_write_config, strip_legacy_min_area, ConfigValidator,
    write_ini_section, strip_unit_settings,
)
# Shared with OWLs that time themselves from their own GPS
from utils.shared_types import parse_switch
from utils.paths import home_dir
from utils.actuation import DEFAULT_OFFSET_CM, GPS_STALE_AFTER_S, SpeedAverager, ActuationCalculator, clamp_geometry
from utils.session_metadata import (clean_session_metadata, CAPTURE_PARAM_KEYS, COLLECT_CAPTURE_DEFAULTS,
                                    COLLECT_LANGUAGES, capture_settings_from, coerce_capture_value,
                                    ini_value, last_pick_values, load_last_pick, presets_from_config,
                                    add_custom_crop, remove_custom_crop, CUSTOM_CROPS_KEY)
from utils.mqtt_manager import CloudFeed, cloud_state_out_topic
from utils.ai_capability import algorithm_refusal
from utils import model_catalog, software_update
from utils import support_bundle
from utils import unit_policy
try:
    from utils.detection_map import MapStore, read_layout
    from utils.map_routes import create_map_blueprint
except ImportError:                 # no NumPy: everything but the maps works
    MapStore = None
try:
    from version import VERSION as _OWL_VERSION, APP_CONTRACT_VERSION
    CONTROLLER_VERSION = str(_OWL_VERSION)
except Exception:
    CONTROLLER_VERSION = 'unknown'
    APP_CONTRACT_VERSION = 1

from controller.networked.collect import (CollectSession, collect_warnings,
                                          thresholds_from_config, parse_provision_command)
from controller.networked.fleet_roster import (FleetRosterError,
                                               FleetPersistenceError,
                                               RESERVATION_TTL_S)

# Device id the controller publishes its own presence under (matches the
# 'owl-controller' device Noktura expects). The cloud bridge forwards
# owl/<id>/status and cloud_out/<id>/state (the slim cloud state).
CONTROLLER_DEVICE_ID = 'owl-controller'

# Rig broker login (3.30). With [MQTT] require_login = True the broker refuses
# a client that does not log in. Each OWL gets a login (its device id and a
# random password) when it is reserved; the controller logs in as
# BROKER_LOGIN_NAME with [MQTT] broker_password. The switch is
# tools/ce_hardening_setup.sh --controller, run as root after the key is
# changed: it sets the broker and restarts it. The controller only reads what
# the broker does (BROKER_CONF) and makes and removes logins through the
# helper that script installs.
BROKER_LOGIN_HELPER = '/usr/local/sbin/owl-broker-login'
BROKER_LOGIN_NAME = 'controller'
BROKER_CONF = '/etc/mosquitto/conf.d/owl_controller.conf'
LOGIN_NOT_APPLIED = 'Rig login setting not applied. Run: sudo bash ~/owl/tools/ce_hardening_setup.sh --controller'
CONTROLLER_STATUS_TOPIC = f'owl/{CONTROLLER_DEVICE_ID}/status'
# Cloud-only (the bridge forwards cloud_out/ to Noktura); nothing local reads it.
CONTROLLER_STATE_TOPIC = cloud_state_out_topic(True, CONTROLLER_DEVICE_ID)
# Cloud commands for the controller itself land here through the bridge
# (owl_cloud_provision.sh networked mode: +/commands -> owl/cloud/<id>/commands).
# Only CONTROLLER_CLOUD_ACTIONS are acted on.
CONTROLLER_CLOUD_COMMANDS_TOPIC = f'owl/cloud/{CONTROLLER_DEVICE_ID}/commands'
CONTROLLER_CLOUD_ACTIONS = frozenset({'upload_request_ack'})
# Retained: the rig's Noktura upload host for networked OWLs (they have no
# [Cloud] section of their own). Read by utils/mqtt_manager.py.
CLOUD_POLICY_TOPIC = 'owl/cloud/policy'
DASHBOARD_UIS = ('full', 'collect')
# A pretend rig instead of a broker and a receiver (map_demo.py)
DEMO = '--demo' in sys.argv or os.environ.get('OWL_DEMO') == '1'
# CONTROLLER.ini section holding the model choice: model (every OWL) and
# model_<owl id> (an OWL told to run something else). Hand-editable.
FLEET_SECTION = 'Fleet'

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

SHARED_DIR = os.path.join(os.path.dirname(__file__), '..', 'shared')

# Model management constants
UPLOADS_DIR = home_dir('uploads')
PROTECTED_MODEL_FILES = set()  # .gitignore protected by secure_filename stripping dots

# Downloads staging directory
DOWNLOADS_DIR = home_dir('downloads')
DOWNLOADS_DIR.mkdir(exist_ok=True)
MAX_DOWNLOADS_SIZE_MB = 2000  # 2GB default staging quota

# Weed painter — needs OpenCV on the controller; degrade gracefully without it
LUT_PROFILES_DIR = UPLOADS_DIR / 'lut_profiles'
try:
    import cv2
    import numpy as np
    from utils.lut_manager import LUTProfileManager, LUTProfileError, MIN_CLASS_PIXELS
    from utils.painter_sessions import (
        PainterSessionStore, PainterError, validate_strokes,
        collect_class_pixels, preview_images, make_thumbnail_jpeg,
    )
    from utils.lut_manager import lut_swatch_png
    painter_store = PainterSessionStore()
    lut_profile_manager = LUTProfileManager(str(LUT_PROFILES_DIR))
    lut_profile_manager.ensure_builtin_profiles()
    PAINTER_AVAILABLE = True
except ImportError as _painter_err:
    painter_store = None
    lut_profile_manager = None
    PAINTER_AVAILABLE = False
    logger.warning(f'Weed painter disabled (OpenCV/numpy missing): {_painter_err}')


def _compute_sha256(filepath):
    """Streaming SHA256 hash for large files."""
    h = hashlib.sha256()
    with open(filepath, 'rb') as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# Spray state shared by push, reconciliation and the buttons
# --------------------------------------------------------------------------

SPRAY_CHOICES = ('off', 'spot', 'blanket', 'map')


def desired_spray(merged):
    """'off' | 'spot' | 'blanket' | 'map' from a merged desired state, or None when
    the screen has not asked for anything yet. Older entries (detection_enable
    / detection_mode, e.g. collect mode) are read too."""
    if merged.get('spray') in SPRAY_CHOICES:
        return merged['spray']
    if merged.get('detection_mode') == 2:
        return 'blanket'
    if 'detection_enable' in merged:
        return 'spot' if merged['detection_enable'] else 'off'
    if merged.get('detection_mode') in (0, 1):
        return 'spot' if merged['detection_mode'] == 0 else 'off'
    return None


def can_map(state):
    """Does this OWL know Map only? One that does reports 'mapping'."""
    return isinstance(state.get('mapping'), dict)


def spray_command(spray):
    """The one command that means `spray` on every OWL version. 'map' is only
    for an OWL that can_map()."""
    if spray == 'map':
        return {'action': 'set_map_only', 'value': True}
    if spray == 'blanket':
        return {'action': 'set_detection_mode', 'value': 2}
    return {'action': 'set_detection_enable', 'value': spray == 'spot'}


def reported_spray(state):
    """(request, reason) an OWL reports. v3.27+ sends 'spray'; older OWLs
    only detection_enable / detection_mode (and never a reason)."""
    spray = state.get('spray')
    if isinstance(spray, dict) and spray.get('request') in SPRAY_CHOICES:
        return spray['request'], spray.get('reason'), spray.get('source')
    if state.get('detection_mode') == 2:
        return 'blanket', None, None
    return ('spot' if state.get('detection_enable') else 'off'), None, None


def without_unit_secrets(payload):
    """An OWL's published config without its token. OWLs before 3.30.3 could
    send it, and the config routes here need no sign-in."""
    if isinstance(payload, dict) and isinstance(payload.get('config'), dict):
        return {**payload, 'config': strip_unit_settings(payload['config'])}
    return payload


class CentralController:
    """Central controller for managing multiple OWLs via MQTT"""

    # Rig broker login (3.30): off unless CONTROLLER.ini turns it on
    broker_password = ''
    require_login = False
    login_wanted = False
    login_error = None

    def __init__(self, config_file=None):
        if config_file is None:
            config_file = home_dir('config', 'CONTROLLER.ini')
        self.config_file = Path(config_file)
        self.config = self._load_config(config_file)

        # Which screen the kiosk opens: the full dashboard, or the simple
        # data-collection screen chosen in in-cab_controller_setup.sh.
        ui = self.config.get('WebDashboard', 'ui', fallback='full').strip().lower()
        self.ui_mode = ui if ui in DASHBOARD_UIS else 'full'
        self.collect = CollectSession()

        # Maps: the OWLs send their detection runs here (owl/<id>/map) and one
        # thread writes them down, so no message waits for the disk
        self.maps = None
        self.map_pieces = queue.Queue(maxsize=64)
        if MapStore is None:
            logger.warning('Maps are off: NumPy is missing. Update the controller')
        else:
            if DEMO:
                shutil.rmtree(home_dir('demo'), ignore_errors=True)
            self.map_layout = read_layout(self.config_file)
            self.maps = MapStore(home_dir('demo', 'maps') if DEMO else home_dir('maps'),
                                 layout=lambda: self.map_layout)

        # MQTT Configuration from config file
        self.broker_host = self.config.get('MQTT', 'broker_ip', fallback='localhost')
        self.broker_port = self.config.getint('MQTT', 'broker_port', fallback=1883)
        self.client_id = self.config.get('MQTT', 'client_id', fallback='owl_central_controller')
        # Rig broker login: the controller's own password, and whether the
        # settings file asks for OWLs to log in. require_login is what the
        # broker does, read in setup_mqtt.
        self.broker_password = self.config.get('MQTT', 'broker_password', fallback='').strip()
        self.login_wanted = (self.config.get('MQTT', 'require_login', fallback='').strip().lower()
                             in ('true', 'yes', 'on', '1'))
        self.require_login = self.login_wanted
        self.login_error = None

        # State management
        self.owls_state = {}
        self.desired_state = {}  # {device_id: {'spray': one of SPRAY_CHOICES, ...}}
        # Reconciliation (check_connections): when each OWL was last sent its
        # spray state, how many sends went unanswered, and what the card says
        self._spray_books()
        self._load_fleet_models()
        self.lwt_timestamps = {}  # {device_id: time.time()} — when LWT marked device offline
        self.mqtt_connected = False
        self.mqtt_lock = threading.Lock()

        # Cloud (Noktura) link — fleet-level, one bridge mirrors the whole fleet.
        # Bridge state comes from a retained $SYS topic on this local broker.
        self.cloud_connected = None  # None = unknown/not configured
        self.cloud_state_topic = None
        self._cloud_feed = CloudFeed()
        self._apply_cloud_config(self.config)

        # Allow 7 missed 2s heartbeats before marking offline
        self.offline_timeout = 15.0  # seconds

        # MQTT client
        self.mqtt_client = None

        # GPS Manager (optional)
        self.gps_manager = None
        gps_source = self.config.get('GPS', 'source', fallback='none').strip().lower()
        # Back-compat: old configs used `enable = True` for TCP
        if gps_source in ('', 'none') and self.config.getboolean('GPS', 'enable', fallback=False):
            gps_source = 'tcp'
        if DEMO:
            gps_source = 'tcp'
        if gps_source not in ('', 'none'):
            try:
                from utils.gps_manager import GPSManager
                self.gps_manager = GPSManager(
                    source=gps_source,
                    port=self.config.getint('GPS', 'nmea_port', fallback=8500),
                    serial_device=self.config.get('GPS', 'port', fallback='/dev/ttyACM0'),
                    baudrate=self.config.getint('GPS', 'baudrate', fallback=9600),
                    boom_width=self.config.getfloat('GPS', 'boom_width', fallback=12.0),
                    track_dir=self.config.get('GPS', 'track_save_directory', fallback='tracks')
                )
                logger.info(f"GPS Manager initialized (source={gps_source})")
            except Exception as e:
                logger.error(f"Failed to initialize GPS Manager: {e}")

        # Actuation calculator (speed-adaptive relay timing)
        self.speed_averager = SpeedAverager(
            window_seconds=self.config.getfloat('Actuation', 'speed_avg_window', fallback=2.0)
        )
        self.actuation_calculator = ActuationCalculator(
            actuation_length_cm=self.config.getfloat('Actuation', 'actuation_length_cm', fallback=10.0),
            offset_cm=self.config.getfloat('Actuation', 'offset_cm', fallback=DEFAULT_OFFSET_CM),
            fallback_duration=self.config.getfloat('Actuation', 'actuation_duration', fallback=0.15),
            fallback_delay=self.config.getfloat('Actuation', 'delay', fallback=0.0),
            min_speed_kmh=self.config.getfloat('Actuation', 'min_speed_kmh',
                                               fallback=ActuationCalculator.MIN_SPEED),
        )
        # False while the nozzle distance is still the default nobody
        # entered; the Spraying panel and the Dashboard say so
        self.offset_configured = self.config.has_option('Actuation', 'offset_cm')
        self._actuation_state = {
            'offset_configured': self.offset_configured,
            'gps_enabled': self.gps_manager is not None,
            'speed_kmh': 0.0,
            'actuation_duration': self.actuation_calculator.fallback_duration,
            'delay': self.actuation_calculator.fallback_delay,
            'source': 'config',
            'gps_status': 'no_gps',
            'coverage_ok': True,
            'min_gap_cm': 0.0,
            'coverage_message': '',
            'actuation_length_cm': self.actuation_calculator.actuation_length_cm,
            'offset_cm': self.actuation_calculator.offset_cm,
        }

        # Fleet roster — persistent registry behind the phone app's
        # "add an OWL" flow. Fully additive: with no config/fleet.json the
        # controller behaves exactly as before, and a roster failure must
        # never take the controller down.
        self.fleet_roster = None
        try:
            from controller.networked.fleet_roster import FleetRoster, ping_probe
            controller_ip = self.config.get('Network', 'static_ip',
                                            fallback='192.168.1.2')
            if controller_ip in ('', 'localhost', '127.0.0.1'):
                controller_ip = '192.168.1.2'
            subnet_prefix = self.config.getint('Network', 'subnet_prefix',
                                               fallback=24)
            self.fleet_roster = FleetRoster(controller_ip,
                                            subnet_prefix=subnet_prefix,
                                            ip_probe=ping_probe)
            logger.info("Fleet roster ready (controller %s/%d)",
                        controller_ip, subnet_prefix)
        except Exception as e:
            # Fail-safe by design (a roster problem must not take the
            # controller down) — but with the full traceback so a real
            # regression isn't reduced to a one-liner.
            logger.error(f"Fleet roster unavailable: {e}", exc_info=True)

        # Fleet software update orchestration (rolling, one device at a time)
        self.fleet_update_lock = threading.Lock()
        self.fleet_update = {
            'active': False,
            'ref': '',
            'queue': [],          # device_ids not yet updated
            'current': '',        # device currently updating
            'include_controller': False,
            'results': {},        # device_id -> complete|rolled_back|error|timeout|aborted
            'error': '',
            'started_at': 0,
            'finished_at': 0,
        }
        self._fleet_update_thread = None

        logger.info(f"Central Controller initialized (broker: {self.broker_host}:{self.broker_port})")

    def _apply_cloud_config(self, config):
        self.cloud_enable = config.getboolean('Cloud', 'enable', fallback=False)
        self.cloud_device_id = config.get('Cloud', 'device_id', fallback='').strip()
        self.cloud_portal_url = config.get('Cloud', 'portal_url', fallback='').strip().rstrip('/')
        self.cloud_storage_host = config.get('Cloud', 'storage_host', fallback='').strip().lower()
        self.cloud_state_topic = (
            f'$SYS/broker/connection/owl-bridge-{self.cloud_device_id}/state'
            if (self.cloud_enable and self.cloud_device_id) else None
        )

    def reload_cloud_config(self):
        """Re-read [Cloud] after provisioning from the collect screen, so the
        Noktura status appears without a controller restart."""
        old_topic = self.cloud_state_topic
        fresh = self._load_config(self.config_file)
        self._apply_cloud_config(fresh)
        self.cloud_connected = None
        if self.mqtt_client and self.mqtt_connected:
            if old_topic and old_topic != self.cloud_state_topic:
                self.mqtt_client.unsubscribe(old_topic)
            if self.cloud_state_topic:
                self.mqtt_client.subscribe(self.cloud_state_topic)
            self._publish_cloud_policy()

    def _publish_cloud_policy(self):
        """Retained upload-host policy for the networked OWLs."""
        if not self.mqtt_client:
            return
        policy = {}
        if self.cloud_enable and self.cloud_storage_host:
            policy['storage_host'] = self.cloud_storage_host
        if self.cloud_enable and self.cloud_portal_url:
            policy['portal_url'] = self.cloud_portal_url
        self.mqtt_client.publish(CLOUD_POLICY_TOPIC, json.dumps(policy), qos=1, retain=True)

    def _handle_controller_cloud_command(self, payload):
        """Commands Noktura sends to the controller itself. Allowlisted: a
        stolen bridge credential must not be able to drive the fleet."""
        action = payload.get('action') if isinstance(payload, dict) else None
        if action not in CONTROLLER_CLOUD_ACTIONS:
            logger.warning(f"Controller cloud command dropped: {action!r}")
            return
        if action == 'upload_request_ack':
            if self.collect.ack_upload(payload.get('id'), payload.get('status'), payload.get('reason'),
                                       details=payload):
                logger.info(f"Upload request {payload.get('id')}: {payload.get('status')} "
                            f"{payload.get('reason') or ''}")

    def _load_config(self, config_file):
        """Load configuration from file"""
        config_path = Path(config_file)
        config = configparser.ConfigParser()

        if config_path.exists():
            config.read(config_path)
            logger.info(f"Config loaded from {config_path}")
        else:
            logger.warning(f"Config file not found at {config_path}, using defaults")
            config.add_section('MQTT')
            config.set('MQTT', 'broker_ip', 'localhost')
            config.set('MQTT', 'broker_port', '1883')
            config.set('MQTT', 'client_id', 'owl_central_controller')

        return config

    def broker_login(self, action, *lines):
        """Run the root helper: add / remove / on / off. Names and passwords
        go on its standard input, one per line. True when it worked."""
        if not os.path.exists(BROKER_LOGIN_HELPER):
            return False
        try:
            done = subprocess.run(['sudo', '-n', BROKER_LOGIN_HELPER, action],
                                  input=''.join(line + '\n' for line in lines),
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            logger.error(f"Broker login helper failed ({action}): {e}")
            return False
        if done.returncode != 0:
            logger.error(f"Broker login helper refused '{action}': "
                         f"{done.stderr.strip() or done.returncode}")
        return done.returncode == 0

    def read_login_requirement(self):
        """What the broker does is what OWLs meet, so that is what the
        controller goes by. When the settings file asks for something else
        the screen says so: a rig that is quietly open, or quietly closed,
        while its settings say otherwise would be worse."""
        try:
            with open(BROKER_CONF, encoding='utf-8') as conf:
                active = any(line.strip() == 'allow_anonymous false' for line in conf)
        except OSError:
            active = False
        self.require_login = active
        self.login_error = LOGIN_NOT_APPLIED if active != self.login_wanted else None
        if self.login_error:
            logger.error(LOGIN_NOT_APPLIED)
        logger.info("Rig broker: %s", 'every OWL must log in' if active else 'open to the rig network')

    def issue_broker_login(self, device_id):
        """A new broker login for an OWL joining the rig. Returns the
        password, shown once in the reserve answer and never stored here, or
        None when this controller cannot make one."""
        password = secrets.token_hex(16)
        return password if self.broker_login('add', device_id, password) else None

    def setup_mqtt(self):
        """Initialize and start MQTT client.

        If the broker is unreachable, starts a background reconnect thread
        with exponential backoff instead of giving up.
        """
        logger.info(f"Setting up MQTT (ID: {self.client_id})")

        self.mqtt_client = mqtt.Client(client_id=self.client_id)
        self.mqtt_client.on_connect = self._on_connect
        self.mqtt_client.on_disconnect = self._on_disconnect
        self.mqtt_client.on_message = self._on_message

        # Last Will — the broker (and the cloud/Noktura via the bridge) sees the
        # controller go offline if it dies. Set BEFORE connect.
        self.mqtt_client.will_set(
            CONTROLLER_STATUS_TOPIC,
            json.dumps({'device_id': CONTROLLER_DEVICE_ID, 'connected': False,
                        'timestamp': time.time()}),
            qos=1, retain=True)

        # Enable paho's built-in auto-reconnect after initial connection is lost
        self.mqtt_client.reconnect_delay_set(min_delay=1, max_delay=60)

        self.read_login_requirement()
        if self.broker_password:
            self.mqtt_client.username_pw_set(BROKER_LOGIN_NAME, self.broker_password)

        if not self._try_mqtt_connect():
            # Start background reconnect instead of giving up
            thread = threading.Thread(target=self._mqtt_background_reconnect, daemon=True)
            thread.start()

    def _try_mqtt_connect(self):
        """Attempt a single MQTT connection. Returns True on success."""
        try:
            logger.info(f"Connecting to MQTT broker at {self.broker_host}:{self.broker_port}")
            self.mqtt_client.connect(self.broker_host, self.broker_port, 60)
            self.mqtt_client.loop_start()
            logger.info("MQTT client loop started")
            return True
        except Exception as e:
            logger.warning(f"Failed to connect to MQTT broker: {e}")
            return False

    def _mqtt_background_reconnect(self):
        """Retry broker connection with exponential backoff (2s -> 60s cap)."""
        delay = 2
        max_delay = 60

        while not self.mqtt_connected:
            logger.info(f"MQTT reconnect: retrying in {delay}s...")
            time.sleep(delay)

            if self._try_mqtt_connect():
                logger.info("MQTT reconnect: connection attempt sent")
                break

            delay = min(delay * 2, max_delay)

    def _on_connect(self, client, userdata, flags, rc):
        """MQTT connection callback"""
        if rc == 0:
            logger.info("Connected to MQTT broker")
            self.mqtt_connected = True

            # Subscribe to all OWL topics
            topics = [
                ("owl/+/state", 0),
                ("owl/+/status", 0),
                ("owl/+/config", 0),
            ]
            # Data collection (local only): capture events, gallery thumbnails,
            # and Noktura's replies to the controller's upload requests.
            topics += [("owl/+/capture", 0), ("owl/+/thumb", 0), ("owl/+/map", 0),
                       (CONTROLLER_CLOUD_COMMANDS_TOPIC, 1)]
            client.subscribe(topics)
            logger.info(f"Subscribed to {len(topics)} topic patterns")
            self._publish_cloud_policy()

            # Cloud bridge link state (retained) — only when cloud is configured
            if self.cloud_state_topic:
                client.subscribe(self.cloud_state_topic)
                logger.info(f"Subscribed to cloud bridge state: {self.cloud_state_topic}")

            # Publish our own presence so the cloud bridge forwards it and Noktura
            # shows the controller (owl-controller) online with version.
            # Retained status once per connect (the LWT covers going away).
            self.mqtt_client.publish(CONTROLLER_STATUS_TOPIC, json.dumps({
                'device_id': CONTROLLER_DEVICE_ID,
                'connected': True,
                'timestamp': time.time(),
            }), qos=1, retain=True)
            self._cloud_feed.reset()
            self._publish_controller_presence()

            logger.info("Clearing potential ghost OWL retained messages...")

        else:
            logger.error(f"Failed to connect to MQTT broker (code: {rc})")
            self.mqtt_connected = False

    def _on_disconnect(self, client, userdata, rc):
        """MQTT disconnection callback"""
        self.mqtt_connected = False
        if rc != 0:
            logger.warning(f"Unexpected MQTT disconnection (code: {rc})")
        else:
            logger.info("Disconnected from MQTT broker")

    def _on_message(self, client, userdata, msg):
        """Process incoming MQTT messages"""
        try:
            # Cloud bridge link state — retained $SYS payload is '1'/'0', not an
            # OWL topic; handle before the owl/<id>/<type> split below.
            if getattr(self, 'cloud_state_topic', None) and msg.topic == self.cloud_state_topic:
                self.cloud_connected = (msg.payload.decode(errors='ignore').strip() == '1')
                return

            if msg.topic == CONTROLLER_CLOUD_COMMANDS_TOPIC:
                try:
                    self._handle_controller_cloud_command(json.loads(msg.payload.decode()))
                except (ValueError, UnicodeDecodeError):
                    logger.warning("Controller cloud command was not JSON")
                return

            topic_parts = msg.topic.split('/')
            if len(topic_parts) < 3:
                return

            device_id = topic_parts[1]
            topic_type = topic_parts[2]

            # Gallery thumbnails are raw JPEG and capture events are high
            # rate: neither belongs in owls_state or counts as a heartbeat.
            if topic_type == 'thumb':
                self.collect.add_thumb(device_id, msg.payload)
                return
            if topic_type == 'capture':
                try:
                    self.collect.add_capture(device_id, json.loads(msg.payload.decode()))
                except (ValueError, UnicodeDecodeError):
                    pass
                return

            if topic_type == 'map':
                try:
                    self.map_pieces.put_nowait((device_id, msg.payload))
                except queue.Full:
                    pass                  # the OWL sends it again
                return

            # Ignore our own controller presence (we publish it for the cloud
            # bridge / Noktura) so it never appears as an OWL in the dashboard.
            if device_id == CONTROLLER_DEVICE_ID:
                return

            # Decode payload
            try:
                payload = json.loads(msg.payload.decode())
            except json.JSONDecodeError:
                return

            current_time = time.time()

            # Update state
            is_reconnect = False
            with self.mqtt_lock:
                if device_id not in self.owls_state:
                    self.owls_state[device_id] = {
                        'device_id': device_id,
                        'first_seen': current_time,
                        'last_seen': current_time,
                        'connected': True
                    }
                    is_reconnect = True
                    logger.info(f"New OWL discovered: {device_id}")
                else:
                    was_connected = self.owls_state[device_id].get('connected', False)
                    if not was_connected:
                        # A heartbeat within 5 s of this OWL's last will was
                        # already in flight when it died. It is dropped: it
                        # used to mark the OWL connected and use up the
                        # rejoin, so an OWL back within the 15 s offline
                        # timeout never had recording, model or tracking
                        # pushed to it again.
                        if (topic_type != 'status'
                                and current_time - self.lwt_timestamps.get(device_id, 0) <= 5):
                            logger.debug(f"Ignored stale heartbeat from {device_id} (just went offline)")
                            return
                        is_reconnect = True

                # Merge payload into state
                if topic_type == 'state':
                    self.owls_state[device_id].update(payload)
                    # 'restart_required' is only meaningful while the OWL
                    # process that set it is alive. A restarted OWL publishes
                    # it empty (or, on older firmware, not at all) — drop the
                    # cached copy when absent so a stale "restart needed"
                    # notice can't outlive the restart it asked for.
                    if 'restart_required' not in payload:
                        self.owls_state[device_id].pop('restart_required', None)
                elif topic_type == 'status':
                    self.owls_state[device_id]['status'] = payload
                elif topic_type == 'config':
                    self.owls_state[device_id]['config'] = without_unit_secrets(payload)
                else:
                    self.owls_state[device_id][topic_type] = payload

                # LWT handling: if status message says disconnected, mark offline immediately
                if topic_type == 'status':
                    if not payload.get('connected', True) or not payload.get('owl_running', True):
                        self.owls_state[device_id]['connected'] = False
                        self.lwt_timestamps[device_id] = current_time
                        is_reconnect = False  # cancel any reconnect flag from stale heartbeat
                        logger.info(f"{device_id} marked offline via LWT/status message")
                        return

                self.owls_state[device_id]['last_seen'] = current_time
                self.owls_state[device_id]['connected'] = True

            # Fleet roster bookkeeping (guarded: roster problems must never
            # break message handling; no-ops for unregistered devices).
            # getattr: tests drive _on_message on partially-built controllers.
            try:
                roster = getattr(self, 'fleet_roster', None)
                if roster is not None:
                    if roster.is_reserved(device_id):
                        roster.confirm(
                            device_id, observed_ip=payload.get('static_ip'))
                        logger.info(f"Fleet: {device_id} auto-confirmed via heartbeat")
                    else:
                        roster.touch(device_id)
                    if payload.get('broker_login'):
                        roster.saw_login(device_id)
            except Exception as e:
                logger.error(f"Fleet roster update failed: {e}")

            # Push desired state on reconnect (outside lock to avoid deadlock).
            # Stale heartbeats just after a last will never get this far.
            if is_reconnect:
                # Back after a restart: camera changes made before it now apply
                collect = getattr(self, 'collect', None)
                if collect is not None:
                    collect.camera_restart.discard(device_id)
                self._push_desired_state(device_id)

            logger.debug(f"Updated {device_id} ({topic_type})")

        except Exception as e:
            logger.error(f"Error processing message on {msg.topic}: {e}")

    def _publish_controller_presence(self):
        """Publish the controller's own state (owl-controller) for the cloud
        bridge, so Noktura shows the controller online with version. Called
        every 2 s; CloudFeed sends it on change or as a 20 s keepalive."""
        if not self.mqtt_client:
            return
        try:
            message = self._cloud_feed.next_message({
                'device_id': CONTROLLER_DEVICE_ID,
                'type': 'controller',
                'version': CONTROLLER_VERSION,
                'connected': True,
                'owl_count': len(self.owls_state),
                'timestamp': time.time(),
                # Farmer-requested uploads; Noktura turns each into a
                # transfer_session for that OWL and acks on our commands topic.
                'upload_requests': self.collect.bridged_upload_requests(),
            })
            if message:
                payload, qos = message
                self.mqtt_client.publish(CONTROLLER_STATE_TOPIC, json.dumps(payload), qos=qos, retain=False)
        except Exception as e:
            logger.error(f"Error publishing controller presence: {e}")

    def check_connections(self):
        """Background thread to check for offline OWLs - runs every 1 second"""
        while True:
            try:
                current_time = time.time()

                with self.mqtt_lock:
                    for device_id, state in list(self.owls_state.items()):
                        last_seen = state.get('last_seen', 0)
                        time_since = current_time - last_seen

                        if time_since > self.offline_timeout:
                            if state.get('connected', False):
                                state['connected'] = False
                                logger.warning(f"{device_id} marked offline ({time_since:.1f}s since last seen)")

                        if time_since > (self.offline_timeout * 4):
                            logger.info(f"Removing stale OWL: {device_id} ({time_since:.1f}s since last seen)")
                            del self.owls_state[device_id]

                self._update_session_state()
                self._reconcile_spray()

                # Cloud presence: CloudFeed decides whether this cycle sends.
                if self.mqtt_connected:
                    self._publish_controller_presence()

                time.sleep(2)

            except Exception as e:
                logger.error(f"Error in connection checker: {e}")
                time.sleep(5)

    # A spray state is re-sent at most this often, and an OWL counts as not
    # responding after this many unanswered sends
    SPRAY_RESEND_S = 4.0
    SPRAY_UNANSWERED_LIMIT = 3

    def _reconcile_spray(self):
        """Every OWL does what the screen shows. A QoS 0 command lost on a
        flaky link, an OWL that rebooted, a stale override: each is noticed
        here and the spray state sent again. When an OWL stopped by itself
        (first-boot, its switch off, an on_error = off fault, a link-loss
        blanket stop) the screen follows the OWL instead: its desired spray
        becomes off and the card shows why, so nothing resumes on its own."""
        if not self.mqtt_client or not self.mqtt_connected:
            return
        self._spray_books()
        now = time.time()
        with self.mqtt_lock:
            owls = {oid: dict(st) for oid, st in self.owls_state.items()
                    if st.get('connected', False) and now - st.get('last_seen', 0) < 3.0}
        for oid, state in owls.items():
            merged = dict(self.desired_state.get('all', {}))
            merged.update(self.desired_state.get(oid, {}))
            desired = self._spray_for(oid, desired_spray(merged))
            if desired is None:
                continue
            reported, reason, source = reported_spray(state)
            spray_block = state.get('spray') if isinstance(state.get('spray'), dict) else {}
            token = spray_block.get('requested_at')
            if (token is not None and oid in self._spray_seen
                    and token != self._spray_seen[oid] and source == 'switch'):
                self._switch_flips.add(oid)
            self._spray_seen[oid] = token
            if now - self._spray_sent_at.get(oid, 0) < self.SPRAY_RESEND_S:
                continue  # its answer to the last send may still be on the way
            flipped = oid in self._switch_flips
            self._switch_flips.discard(oid)
            if reported != desired and source == 'switch' and flipped:
                # The operator just flipped this OWL's own switch: newer than
                # the screen, so the screen follows it. (Only a fresh flip: a
                # lost Stop command must be re-sent, not overruled.)
                self.desired_state.setdefault(oid, {})['spray'] = reported
                desired = reported
            if reported == desired:
                self._set_spray_notice(oid, None)
                self._spray_unanswered[oid] = 0
                continue
            refusal = spray_block.get('refusal') or {}
            if desired in ('map', 'spot') and refusal.get('request') == desired:
                # It cannot start (its cab switch, its classes): the screen
                # shows what it is doing, and asking again changes nothing
                self.desired_state.setdefault(oid, {})['spray'] = reported
                self._spray_unanswered[oid] = 0
                self._set_spray_notice(oid, None)
                logger.info(f"{oid} refused {desired} ({refusal.get('reason')})")
                continue
            if reason and reported == 'off':
                # The OWL stopped and said why: adopt it (screen shows off)
                self.desired_state.setdefault(oid, {})['spray'] = 'off'
                self._spray_unanswered[oid] = 0
                self._set_spray_notice(oid, None)
                logger.info(f"{oid} stopped spraying ({reason}); its button now shows off")
                continue
            self.mqtt_client.publish(f"owl/{oid}/commands", json.dumps(spray_command(desired)))
            self._spray_sent_at[oid] = now
            count = self._spray_unanswered.get(oid, 0) + 1
            self._spray_unanswered[oid] = count
            logger.warning(f"{oid} reports spray={reported}, screen shows {desired}: re-sent ({count})")
            if count >= self.SPRAY_UNANSWERED_LIMIT:
                self._set_spray_notice(oid, 'Not responding to commands')

    def _spray_books(self):
        """Reconciliation bookkeeping, created on first use: when each OWL
        was last sent its spray state, unanswered sends, the last request
        token each OWL reported, and OWLs whose own switch just changed."""
        if not hasattr(self, '_spray_sent_at'):
            self._spray_sent_at = {}
            self._spray_unanswered = {}
            self._spray_seen = {}
            self._switch_flips = set()

    def _set_spray_notice(self, oid, text):
        with self.mqtt_lock:
            if oid in self.owls_state:
                self.owls_state[oid]['controller_notice'] = text

    def _set_all(self, key, value):
        """A fleet-wide choice: stored once under 'all' and cleared from every
        per-OWL entry, including OWLs not connected right now. Writing it into
        each listed OWL instead left an override behind for any OWL that was
        offline, which won over a later Stop all when it came back."""
        self.desired_state.setdefault('all', {})[key] = value
        for oid, desired in self.desired_state.items():
            if oid != 'all':
                desired.pop(key, None)

    def _merged_desired(self, device_id):
        merged = dict(self.desired_state.get('all', {}))
        merged.update(self.desired_state.get(device_id, {}))
        return merged

    def _update_session_state(self):
        """Auto-start/stop the GPS session while any OWL is detecting or
        recording (recording-only rigs need the track and distance too)."""
        if not self.gps_manager:
            return
        any_detecting = any(
            s.get('detection_enable', False) or s.get('image_sample_enable', False)
            or reported_spray(s)[0] == 'map'
            for s in self.owls_state.values()
            if s.get('connected', False)
        )
        if any_detecting and not self.gps_manager.session_active:
            self.gps_manager.start_session()
        elif not any_detecting and self.gps_manager.session_active:
            self.gps_manager.stop_session()

    def _load_fleet_models(self):
        """[Fleet] model (every OWL) and model_<owl id> (one OWL that differs)
        from CONTROLLER.ini into desired_state, so a restarted controller
        still puts each OWL back on its model."""
        if not self.config.has_section(FLEET_SECTION):
            return
        for key, value in self.config.items(FLEET_SECTION):
            value = value.strip()
            if not value:
                continue
            if key == 'model':
                self.desired_state.setdefault('all', {})['model'] = value
            elif key.startswith('model_'):
                self.desired_state.setdefault(key[len('model_'):], {})['model'] = value

    def _remember_model(self, device_id, model):
        """Keep the model choice in desired_state and CONTROLLER.ini [Fleet].
        Choosing for all OWLs clears any one-OWL choices."""
        values = {}
        if device_id == 'all':
            self.desired_state.setdefault('all', {})['model'] = model
            values['model'] = model
            for oid, desired in self.desired_state.items():
                if oid != 'all' and desired.pop('model', None) is not None:
                    values[f'model_{oid}'] = ''
        else:
            self.desired_state.setdefault(device_id, {})['model'] = model
            values[f'model_{device_id}'] = model
        try:
            write_ini_section(self.config_file, FLEET_SECTION, values)
            if not self.config.has_section(FLEET_SECTION):
                self.config.add_section(FLEET_SECTION)
            for key, value in values.items():
                self.config.set(FLEET_SECTION, key, value)
        except OSError as e:
            # Still applied live; only a controller restart forgets it
            logger.warning(f"Could not save the model choice to [{FLEET_SECTION}]: {e}")

    def _push_desired_state(self, device_id):
        """Push stored desired state to a (re)connected OWL device."""
        # Merge 'all' defaults with device-specific overrides
        merged = {}
        merged.update(self.desired_state.get('all', {}))
        merged.update(self.desired_state.get(device_id, {}))

        if not merged:
            return

        topic = f"owl/{device_id}/commands"
        spray = self._spray_for(device_id, desired_spray(merged))
        if spray is not None:
            # Exactly one command, with the same meaning on old and new OWLs
            # (an old OWL in blanket turned everything off on
            # set_detection_enable false, so sending both undid a blanket)
            self.mqtt_client.publish(topic, json.dumps(spray_command(spray)))
            self._spray_books()
            self._spray_sent_at[device_id] = time.time()
            logger.info(f"Pushed spray={spray} to {device_id}")

        # Capture settings and the run's labels go before recording, so a
        # rejoining OWL's first image already carries them.
        if merged.get('capture_params'):
            payload = json.dumps({'action': 'set_capture_params', 'params': merged['capture_params']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed capture params to {device_id}")

        if merged.get('session_metadata'):
            payload = json.dumps({'action': 'set_session_metadata', **merged['session_metadata']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed session metadata to {device_id}")

        if 'image_sample_enable' in merged:
            payload = json.dumps({'action': 'set_image_sample_enable', 'value': merged['image_sample_enable']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed image_sample_enable={merged['image_sample_enable']} to {device_id}")

        if merged.get('image_sample_enable') and merged.get('recording_paused'):
            payload = json.dumps({'action': 'set_recording_paused', 'value': True})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed recording_paused to {device_id}")

        if 'map_classes' in merged:
            payload = json.dumps({'action': 'set_map_classes', 'value': merged['map_classes']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed map_classes={merged['map_classes']} to {device_id}")

        if 'detect_classes' in merged:
            payload = json.dumps({'action': 'set_detect_classes', 'value': merged['detect_classes']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed detect_classes={merged['detect_classes']} to {device_id}")

        # Only when it differs: re-sending the same model reloads it
        if merged.get('model') and merged['model'] != self.owls_state.get(device_id, {}).get('current_model'):
            payload = json.dumps({'action': 'set_model', 'value': merged['model']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed model={merged['model']} to {device_id}")

        if 'tracking_enabled' in merged:
            payload = json.dumps({'action': 'set_tracking', 'value': merged['tracking_enabled']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed tracking_enabled={merged['tracking_enabled']} to {device_id}")

        # Painted LUT profile — the .npz persists on the OWL's disk, so a
        # reconnecting unit only needs the activation commands re-asserted.
        if 'lut_profile' in merged:
            payload = json.dumps({'action': 'set_lut_profile', 'name': merged['lut_profile']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed lut_profile={merged['lut_profile']} to {device_id}")

        if 'lut_sensitivity' in merged:
            payload = json.dumps({'action': 'set_lut_sensitivity', 'value': merged['lut_sensitivity']})
            self.mqtt_client.publish(topic, payload)
            logger.info(f"Pushed lut_sensitivity={merged['lut_sensitivity']} to {device_id}")

    def _actuation_broadcast_loop(self):
        """Broadcast computed actuation params to all connected OWLs every 1s."""
        while True:
            try:
                self._actuation_broadcast_once()
                time.sleep(1.0)
            except Exception as e:
                logger.error(f"Error in actuation broadcast loop: {e}")
                time.sleep(2.0)

    def _actuation_broadcast_once(self):
        """One pass of the loop: controller GPS speed -> spray timing ->
        every connected OWL."""
        # Read speed from GPS manager
        speed_kmh = None
        raw_speed = None
        gps_status = 'no_gps'
        fix = None

        if self.gps_manager:
            gps_state = self.gps_manager.get_state()
            fix = gps_state.get('fix', {})
            conn = gps_state.get('connection', {})

            # GPSState drops a speed older than 3 s or without a valid
            # fix; fix_valid is checked here too so a source that
            # reports speed on its own can't time the boom from a void fix
            if fix.get('speed_kmh') is not None and fix.get('fix_valid'):
                raw_speed = fix['speed_kmh']
                avg = self.speed_averager.add_sample(raw_speed)
                speed_kmh = avg
                gps_status = 'active'
            else:
                # GPS connected but no valid fix. The last good average
                # is trustworthy only briefly; past the window the speed
                # is genuinely unknown and speed_kmh stays None so
                # compute() reverts to the configured duration/delay.
                # (Both branches here used to do the same thing, so the
                # last speed ever seen was reused indefinitely.)
                ssu = self.speed_averager.seconds_since_update()
                if ssu is not None and ssu < GPS_STALE_AFTER_S:
                    speed_kmh = self.speed_averager.get_fallback_speed()
                    gps_status = 'stale'

        # Compute avg loop time across all OWLs
        loop_times = []
        with self.mqtt_lock:
            for state in self.owls_state.values():
                lt = state.get('avg_loop_time_ms', 0)
                if lt > 0:
                    loop_times.append(lt)
        avg_loop_time = sum(loop_times) / len(loop_times) if loop_times else 0.0

        # Compute actuation params (duration stretches to cover the
        # ground travelled between frames)
        result = self.actuation_calculator.compute(speed_kmh, avg_loop_time,
                                                   sample_kmh=raw_speed)

        # Check coverage
        coverage = self.actuation_calculator.check_coverage(
            speed_kmh, avg_loop_time
        )

        # Update state
        self._actuation_state = {
            'speed_kmh': round(speed_kmh or 0.0, 2),
            'actuation_duration': result['actuation_duration'],
            'delay': result['delay'],
            'source': result['source'],
            'gps_status': gps_status,
            'coverage_ok': coverage['coverage_ok'],
            'min_gap_cm': coverage['min_gap_cm'],
            'coverage_message': coverage['message'],
            'actuation_length_cm': self.actuation_calculator.actuation_length_cm,
            'offset_cm': self.actuation_calculator.offset_cm,
            'offset_configured': self.offset_configured,
            'gps_enabled': self.gps_manager is not None,
            'avg_loop_time_ms': round(avg_loop_time, 1),
        }

        # Broadcast to all connected OWLs
        if self.mqtt_client and self.mqtt_connected:
            # Geometry and speed are additive: an OWL timing itself from
            # its own GPS keeps its duration/delay but adopts the
            # geometry set here, and uses the speed for its warning.
            payload = json.dumps({
                'action': 'set_actuation_params',
                'actuation_duration': result['actuation_duration'],
                'delay': result['delay'],
                'source': result['source'],
                'actuation_length_cm': self.actuation_calculator.actuation_length_cm,
                'offset_cm': self.actuation_calculator.offset_cm,
                'offset_configured': self.offset_configured,
                'speed_kmh': round(speed_kmh, 2) if speed_kmh is not None else None,
            })
            with self.mqtt_lock:
                for owl_id, state in self.owls_state.items():
                    if state.get('connected', False):
                        topic = f"owl/{owl_id}/commands"
                        self.mqtt_client.publish(topic, payload)

        # Broadcast GPS position so OWLs can embed it in image EXIF
        self._broadcast_gps_to_owls(fix)

    def collect_maps(self):
        """Thread: write down the runs the OWLs send, and tell each how much
        of it is here."""
        while True:
            device_id, payload = self.map_pieces.get()
            self.collect_map_piece(device_id, payload)

    def collect_map_piece(self, device_id, payload):
        try:
            piece = json.loads(payload)
            answer = self.maps.receive(piece) if self.maps and isinstance(piece, dict) else None
        except (ValueError, OSError) as e:
            logger.error(f'Map data from {device_id} not saved: {e}')
            return
        if answer and self.mqtt_client:
            self.mqtt_client.publish(f'owl/{device_id}/commands', json.dumps(answer))

    def use_map_layout(self, layout):
        """A boom layout just saved: for new maps, and the area on the GPS tab."""
        self.map_layout = layout
        if self.gps_manager:
            self.gps_manager.session.boom_width_m = layout['width']

    def _broadcast_gps_to_owls(self, fix):
        """Publish the current GPS fix to owl/{id}/gps for all connected OWLs.

        OWLs already subscribe to this topic (browser geolocation uses it in
        standalone mode) and embed the position in saved-image EXIF. Optional
        fields are included only when present — never invented.
        """
        if not (self.mqtt_client and self.mqtt_connected):
            return
        if not fix or not fix.get('fix_valid') or fix.get('latitude') is None:
            return

        payload = {
            'latitude': fix['latitude'],
            'longitude': fix['longitude'],
            'timestamp': time.time(),
        }
        # 'accuracy' is metres. HDOP has no unit and stays in 'hdop'.
        if fix.get('accuracy_m') is not None:
            payload['accuracy'] = fix['accuracy_m']
        # How old the fix already was when sent: a fix stays valid for 10 s
        # here, and at 15 km/h that is 40 m of travel.
        if fix.get('age_seconds') is not None:
            payload['age_s'] = fix['age_seconds']
        for key in ('hdop', 'altitude', 'speed_kmh', 'heading', 'satellites', 'fix_quality',
                    'utc_time', 'utc_date'):
            if fix.get(key) is not None:
                payload[key] = fix[key]
        # Every weed is counted once by how far each picture reaches
        if self.maps and self.map_layout['view']:
            payload['view_m'] = self.map_layout['view']

        message = json.dumps(payload)
        with self.mqtt_lock:
            for owl_id, state in self.owls_state.items():
                if state.get('connected', False):
                    self.mqtt_client.publish(f"owl/{owl_id}/gps", message)

    def get_owls(self):
        """Get current state of all OWLs"""
        with self.mqtt_lock:
            owls_copy = json.loads(json.dumps(self.owls_state, default=str))

        # Add computed fields
        for device_id, state in owls_copy.items():
            last_seen = state.get('last_seen', 0)
            state['seconds_since_update'] = time.time() - last_seen
            state['last_seen_formatted'] = datetime.fromtimestamp(last_seen).strftime(
                '%H:%M:%S') if last_seen else 'Never'

        return {
            'owls': owls_copy,
            'mqtt_connected': self.mqtt_connected,
            'controller_time': time.time(),
            'owl_count': len(owls_copy)
        }

    def get_recent_owls(self, ttl=8):
        """Get only recently active OWLs"""
        now = time.time()
        recent = {}

        with self.mqtt_lock:
            for oid, state in list(self.owls_state.items()):
                last_seen = state.get("last_seen", 0)
                time_since = now - last_seen

                if time_since <= ttl:
                    recent[oid] = dict(state)
                else:
                    logger.debug(f"Dropping stale OWL {oid} from get_recent_owls (TTL exceeded)")

        return recent

    def get_fleet_view(self):
        """Roster merged with live state — feeds /api/fleet and /api/owls.

        Returns (devices, reservations, live_unregistered_ids). With an
        empty/absent roster this is equivalent to today's live view.
        """
        live = self.get_recent_owls(ttl=8)
        if self.fleet_roster is None:
            return [], [], list(live.keys())

        registered, reservations = self.fleet_roster.snapshot()
        devices = []
        for record in registered:
            device = {
                'device_id': record['device_id'],
                'number': record['number'],
                'name': record['name'],
                'assigned_ip': record['assigned_ip'],
                'status': 'registered',
                'last_seen': record.get('last_confirmed'),
                'connected': False,
                # On a rig that asks for a login: registered, never seen
                # with one, and not connected now
                'needs_login': bool(self.require_login and not record.get('login_seen')
                                    and record['device_id'] not in live),
            }
            live_state = live.get(record['device_id'])
            if live_state:
                device.update({
                    'connected': live_state.get('connected', True),
                    'last_seen': live_state.get('last_seen'),
                    'cpu_temp': live_state.get('cpu_temp'),
                    'cpu_percent': live_state.get('cpu_percent'),
                    'detection_enable': live_state.get('detection_enable'),
                })
            devices.append(device)

        registered_ids = {record['device_id'] for record in registered}
        unregistered = [oid for oid in live if oid not in registered_ids]
        return devices, reservations, unregistered

    def request_device_config(self, device_id, timeout=3.0):
        """Send get_config command and poll for the response in owls_state"""
        if not self.mqtt_connected or not self.mqtt_client:
            return None

        # Clear any stale config data
        with self.mqtt_lock:
            if device_id in self.owls_state:
                self.owls_state[device_id].pop('config', None)

        # Send the get_config command
        topic = f"owl/{device_id}/commands"
        payload = json.dumps({'action': 'get_config'})
        self.mqtt_client.publish(topic, payload)

        # Poll for the config response
        start = time.time()
        while time.time() - start < timeout:
            with self.mqtt_lock:
                state = self.owls_state.get(device_id, {})
                config_data = state.get('config')
                if config_data and isinstance(config_data, dict) and 'config' in config_data:
                    return config_data
            time.sleep(0.1)

        logger.warning(f"Timeout waiting for config from {device_id}")
        return None

    def list_local_presets(self):
        """List INI config files in the config/ directory"""
        config_dir = home_dir('config')
        presets = []
        if config_dir.exists():
            for ini_file in sorted(config_dir.glob('*.ini')):
                # Skip device-resident geometry and *_TEMPLATE.ini docs — not selectable presets.
                if ini_file.name == GEOMETRY_FILE or ini_file.name.endswith('_TEMPLATE.ini'):
                    continue
                presets.append({
                    'name': ini_file.stem,
                    'filename': ini_file.name,
                    'path': str(ini_file),
                    'is_default': ini_file.name in ('GENERAL_CONFIG.ini', 'CONTROLLER.ini')
                })
        return presets

    def read_preset(self, filename):
        """Read a preset INI file and return as dict"""
        config_dir = home_dir('config')
        config_path = config_dir / filename

        if not config_path.exists():
            return None

        # Security: only allow files in the config directory
        if not config_path.resolve().parent == config_dir.resolve():
            return None

        config = configparser.ConfigParser()
        config.read(config_path)

        config_dict = {}
        for section in config.sections():
            config_dict[section] = dict(config[section])
        # This route is open to the rig network
        config_dict = strip_unit_settings(config_dict)

        return {
            'config': config_dict,
            'config_name': filename,
            'config_path': str(config_path)
        }

    # -- Tool-compatible interface (used by agent_engine) ----------------

    @property
    def current_state(self):
        """Return first connected OWL's state (tools need a flat dict)."""
        for state in self.owls_state.values():
            if state.get('connected'):
                return state
        return {}

    @property
    def owl_config(self):
        """Return the full config dict from the first connected OWL.

        OWLs publish their config on the 'config' topic, stored as
        owls_state[device_id]['config'].  This is a nested dict with
        section names as keys (e.g. 'GreenOnBrown', 'System').
        Returns ``None`` if no OWL config is available.
        """
        for state in self.owls_state.values():
            if state.get('connected') and state.get('config'):
                return state['config']
        return None

    def _send_command(self, action, **kwargs):
        """Tool-compatible command interface. Broadcasts to all OWLs."""
        if action == 'set_config':
            section = kwargs.get('section', 'GreenOnBrown')
            key = kwargs.get('key')
            val = kwargs.get('value')
            if section and section != 'GreenOnBrown':
                return self.send_command('all', 'set_config_section',
                                         {'section': section, 'params': {key: str(val)}})
            value = {'key': key, 'value': val}
        elif action == 'save_sensitivity_preset':
            return self._broadcast_raw({'action': action, **kwargs})
        elif action == 'delete_sensitivity_preset':
            return self._broadcast_raw({'action': action, **kwargs})
        elif action == 'install_algorithm':
            return self._broadcast_raw({
                'action': action,
                'name': kwargs.get('name'),
                'code': kwargs.get('code'),
                'description': kwargs.get('description', ''),
            })
        else:
            if kwargs and 'value' not in kwargs:
                logger.warning(
                    f"_send_command: action '{action}' has kwargs "
                    f"{list(kwargs.keys())} that may be dropped"
                )
            value = kwargs.get('value') if kwargs else None
        return self.send_command('all', action, value)

    def _broadcast_raw(self, payload):
        """Publish a raw payload to all connected OWLs."""
        if not self.mqtt_connected or not self.mqtt_client:
            return {'success': False, 'error': 'MQTT not connected'}
        sent_to = []
        with self.mqtt_lock:
            for owl_id, state in self.owls_state.items():
                if state.get('connected', False):
                    self.mqtt_client.publish(f"owl/{owl_id}/commands", json.dumps(payload))
                    sent_to.append(owl_id)
        return {'success': True, 'message': f'Sent to {len(sent_to)} OWLs'}

    def set_detection_enable(self, value):
        """Tool-compatible detection toggle. True/False only: None here
        would toggle, which no tool call means."""
        try:
            value = parse_switch(value)
        except ValueError as e:
            return {'success': False, 'error': f'set_detection_enable: {e}', 'refused': True}
        return self.send_command('all', 'toggle_detection', value)

    def set_sensitivity_level(self, level):
        """Tool-compatible sensitivity setter."""
        return self.send_command('all', 'set_sensitivity', level.lower())

    def algorithm_refusal(self, device_id, algorithm):
        """Plain reason the target OWL(s) cannot switch to `algorithm`, or
        None. The standalone rule (utils/ai_capability.algorithm_refusal)
        applied to each OWL's own reported state. A broadcast is refused
        whole: a boom half on AI and half on colour is not what was asked."""
        with self.mqtt_lock:
            if device_id == 'all':
                targets = {oid: dict(st) for oid, st in self.owls_state.items()
                           if st.get('connected', False)}
            else:
                targets = {device_id: dict(self.owls_state.get(device_id, {}))}
        refused = {}
        for oid, state in targets.items():
            reason = algorithm_refusal(algorithm, state.get('ai'), state.get('lut_profile'))
            if reason:
                refused[oid] = reason
        if not refused:
            return None
        reason = next(iter(refused.values()))
        if device_id == 'all':
            return f"{', '.join(sorted(refused))}: {reason}"
        return reason

    def _store_spray(self, device_id, spray):
        """Remember what the screen asks for, so reconnects and
        reconciliation can put each OWL back to it."""
        self._spray_books()
        if device_id == 'all':
            self._set_all('spray', spray)
            with self.mqtt_lock:
                targets = list(self.owls_state)
        else:
            self.desired_state.setdefault(device_id, {})['spray'] = spray
            targets = [device_id]
        now = time.time()
        for oid in targets:
            self._spray_sent_at[oid] = now
            self._spray_unanswered[oid] = 0
            self._set_spray_notice(oid, None)

    def _spray_for(self, oid, spray):
        """What `spray` means for this OWL: one too old for Map only is off."""
        if spray == 'map' and not can_map(self.owls_state.get(oid, {})):
            return 'off'
        return spray

    def _set_map_only(self, device_id, on):
        """Map only on: detection for the map, every output off. Off ends Map
        only and leaves an OWL that is doing anything else alone."""
        with self.mqtt_lock:
            known = {oid: dict(st) for oid, st in self.owls_state.items()}
        targets = [oid for oid, st in known.items() if st.get('connected', False)
                   and device_id in ('all', oid)]
        if on:
            if not any(can_map(known[oid]) for oid in targets):
                return {'success': False, 'refused': True,
                        'error': ('Update the OWLs to use Map only.' if targets
                                  else 'No OWL connected.')}
            self._store_spray(device_id, 'map')
        else:
            targets = [oid for oid in targets
                       if desired_spray(self._merged_desired(oid)) == 'map'
                       or reported_spray(known[oid])[0] == 'map']
            for oid, desired in list(self.desired_state.items()):
                if desired.get('spray') == 'map' and (device_id == 'all' or oid == device_id):
                    desired['spray'] = 'off'
            self._spray_books()
            for oid in targets:
                if device_id != 'all':
                    self.desired_state.setdefault(oid, {})['spray'] = 'off'
                self._spray_sent_at[oid] = time.time()
                self._spray_unanswered[oid] = 0
        sent_to = []
        for oid in targets:
            payload = (spray_command(self._spray_for(oid, 'map')) if on
                       else {'action': 'set_map_only', 'value': False})
            result = self.mqtt_client.publish(f"owl/{oid}/commands", json.dumps(payload))
            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                sent_to.append(oid)
        return {'success': len(sent_to) == len(targets),
                'message': f"Sent to {len(sent_to)} OWLs", 'targets': sent_to}

    def _send_hold(self, device_id, lease):
        """hold_spray to each target. An OWL from before v3.27 has no lease:
        it gets the old blanket on / off instead (the screen's hold button
        sends 0 on release)."""
        with self.mqtt_lock:
            if device_id == 'all':
                targets = {oid: dict(st) for oid, st in self.owls_state.items()
                           if st.get('connected', False)}
            else:
                targets = {device_id: dict(self.owls_state.get(device_id, {}))}
        sent_to = []
        for oid, state in targets.items():
            if 'spray' in state:
                payload = {'action': 'hold_spray', 'value': lease}
            else:
                payload = {'action': 'set_detection_mode', 'value': 2 if lease else 1}
            result = self.mqtt_client.publish(f"owl/{oid}/commands", json.dumps(payload))
            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                sent_to.append(oid)
        return {'success': bool(sent_to) or device_id == 'all',
                'message': f"Sent to {len(sent_to)} OWLs", 'targets': sent_to}

    def send_command(self, device_id, action, value=None):
        """Send command to OWL(s)"""
        if not self.mqtt_connected or not self.mqtt_client:
            return {'success': False, 'error': 'MQTT not connected'}

        if action == 'set_algorithm':
            reason = self.algorithm_refusal(device_id, str(value or '').lower())
            if reason:
                return {'success': False, 'error': reason, 'refused': True}

        # On/off commands: a value that is not clearly on or off is refused
        # (the string "false" used to count as on and started spraying).
        # None still means "toggle" where the action supports it.
        if action in ('toggle_detection', 'toggle_recording', 'set_recording_paused',
                      'set_map_only') and value is not None:
            try:
                value = parse_switch(value)
            except ValueError as e:
                return {'success': False, 'error': f'{action}: {e}', 'refused': True}
        if action in ('set_recording_paused', 'set_map_only') and value is None:
            return {'success': False, 'error': f'{action} needs true or false', 'refused': True}

        # Build payload
        payload = {'action': action}

        if action == 'toggle_detection':
            # Absolute when a value is given; an old client without one
            # toggles from what the screen shows, never from what the OWL
            # last reported (a flip of a stale report inverted the button)
            if value is None and device_id != 'all':
                value = desired_spray(self._merged_desired(device_id)) != 'spot'
            spray = 'spot' if value else 'off'
            payload = spray_command(spray)
            self._store_spray(device_id, spray)

        elif action == 'toggle_recording':
            if value is None and device_id != 'all':
                value = not self._merged_desired(device_id).get('image_sample_enable', False)
            payload = {'action': 'set_image_sample_enable', 'value': bool(value)}
            if device_id == 'all':
                self._set_all('image_sample_enable', bool(value))
            else:
                self.desired_state.setdefault(device_id, {})['image_sample_enable'] = bool(value)

        elif action == 'set_map_only':
            return self._set_map_only(device_id, value)

        elif action == 'toggle_all_nozzles':
            # Blanket on/off, for the OWL asked (it used to set the fleet)
            spray = 'blanket' if value else 'off'
            payload = spray_command(spray)
            self._store_spray(device_id, spray)

        elif action == 'set_detection_mode':
            # 0 spot, 1 off, 2 blanket (the AI assistant's set_detection
            # tool). It used to fall through to the generic branch, which
            # sent it but never recorded it: reconciliation then put the OWLs
            # back to what the screen last asked for, undoing an "off".
            try:
                spray = {0: 'spot', 1: 'off', 2: 'blanket'}[int(value)]
            except (KeyError, TypeError, ValueError):
                return {'success': False, 'refused': True,
                        'error': f'set_detection_mode: {value!r} is not 0, 1 or 2'}
            if isinstance(value, bool) or (isinstance(value, float) and value != int(value)):
                return {'success': False, 'refused': True,
                        'error': f'set_detection_mode: {value!r} is not 0, 1 or 2'}
            payload = spray_command(spray)
            self._store_spray(device_id, spray)

        elif action == 'hold_spray':
            # Hold to spray: a lease the OWL ends by itself <= 1.5 s after the
            # last renew. Not stored: nothing to restore on reconnect.
            try:
                lease = max(0, min(1500, int(value or 0)))
            except (TypeError, ValueError):
                lease = 0
            return self._send_hold(device_id, lease)

        elif action == 'set_recording_paused':
            payload = {'action': 'set_recording_paused', 'value': bool(value)}
            # Kept so an OWL that rejoins mid-pause doesn't start saving
            self.desired_state.setdefault('all', {})['recording_paused'] = bool(value)

        elif action == 'set_map_classes':
            payload = {'action': 'set_map_classes', 'value': value}
            self.desired_state.setdefault('all', {})['map_classes'] = value

        elif action == 'set_detect_classes':
            payload = {'action': 'set_detect_classes', 'value': value}
            # Store so reconnecting OWLs get the class filter
            self.desired_state.setdefault('all', {})['detect_classes'] = value

        elif action == 'set_model':
            payload = {'action': 'set_model', 'value': value}
            self._remember_model(device_id, value)

        elif action in ('set_run_on', 'delete_model'):
            if not isinstance(value, dict) or not value.get('model'):
                return {'success': False, 'error': f'{action} needs a model', 'refused': True}
            if action == 'set_run_on' and value.get('run_on') not in model_catalog.RUN_ON:
                return {'success': False, 'error': 'run_on must be auto, hailo or cpu', 'refused': True}
            # request_id comes back in the OWL's state['model_action']
            payload = {'action': action, **{k: value[k] for k in ('model', 'run_on', 'request_id') if k in value}}

        elif action == 'retry_hailo':
            payload = {'action': 'retry_hailo'}

        elif action == 'set_tracking':
            payload = {'action': 'set_tracking', 'value': value}
            if device_id == 'all':
                self._set_all('tracking_enabled', value)
            else:
                self.desired_state.setdefault(device_id, {})['tracking_enabled'] = value

        elif action == 'set_sensitivity':
            payload = {'action': 'set_sensitivity_level', 'level': value}

        elif action == 'set_config':
            payload = {
                'action': 'set_greenonbrown_param',
                'param': value.get('key'),
                'value': value.get('value')
            }

        elif action == 'set_greenongreen_param':
            payload = {
                'action': 'set_config_section',
                'section': 'GreenOnGreen',
                'params': {value.get('key'): str(value.get('value'))}
            }

        elif action == 'set_config_section':
            payload = {
                'action': 'set_config_section',
                'section': value.get('section'),
                'params': value.get('params')
            }

        elif action == 'set_capture_params':
            params = {k: v for k, v in (value or {}).items() if k in CAPTURE_PARAM_KEYS}
            payload = {'action': 'set_capture_params', 'params': params}
            # Reconnecting OWLs get the same capture settings as the rest.
            self.desired_state.setdefault('all', {}).setdefault('capture_params', {}).update(params)

        elif action == 'set_session_metadata':
            # Fields spread flat into the payload: the OWL handler reads
            # them from the command itself, not from a nested value.
            payload = {'action': 'set_session_metadata', **clean_session_metadata(value)}

        elif action == 'save_config':
            value = value or {}
            payload = {
                'action': 'save_config',
                'filename': value.get('filename'),
                'name': value.get('name'),
                'notes': value.get('notes'),
            }

        elif action == 'set_active_config':
            payload = {
                'action': 'set_active_config',
                'config': value
            }

        elif action == 'save_geometry':
            payload = {
                'action': 'save_geometry',
                'params': (value or {}).get('params', {})
            }

        elif action == 'set_preview_mode':
            payload = {
                'action': 'set_preview_mode',
                'mode': (value or {}).get('mode', 'cropped')
            }

        elif action == 'restart_service':
            payload = {'action': 'restart_service'}

        elif action == 'shutdown':
            payload = {'action': 'shutdown'}

        else:
            payload = {'action': action, 'value': value}

        # Publish
        if device_id == 'all':
            sent_to = []
            with self.mqtt_lock:
                for owl_id, state in self.owls_state.items():
                    if state.get('connected', False):
                        topic = f"owl/{owl_id}/commands"
                        result = self.mqtt_client.publish(topic, json.dumps(payload))
                        if result.rc == mqtt.MQTT_ERR_SUCCESS:
                            sent_to.append(owl_id)

            logger.info(f"Broadcast '{action}' to {len(sent_to)} OWLs")
            return {'success': True, 'message': f"Sent to {len(sent_to)} OWLs", 'targets': sent_to}
        else:
            topic = f"owl/{device_id}/commands"
            result = self.mqtt_client.publish(topic, json.dumps(payload))

            if result.rc == mqtt.MQTT_ERR_SUCCESS:
                logger.info(f"Sent '{action}' to {device_id}")
                return {'success': True, 'message': f"Sent to {device_id}"}
            else:
                logger.error(f"Failed to publish to {device_id} (code: {result.rc})")
                return {'success': False, 'error': f"Publish failed (code: {result.rc})"}

    # ------------------------------------------------------------------
    # Fleet software updates (rolling, sequential, abort on first failure)
    # ------------------------------------------------------------------

    # Shared with owl_update.sh preflight and mqtt_manager._handle_update_software
    UPDATE_REF_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$'
    # Per-device ceiling: fetch + pip + restart + health check, on 4G
    FLEET_UPDATE_DEVICE_TIMEOUT = 900  # seconds
    # Install AI pulls PyTorch: wait as long as the OWL's own unit may run
    FLEET_AI_INSTALL_DEVICE_TIMEOUT = software_update.RUNTIME_MAX_S + 120
    FLEET_TERMINAL_STATUSES = ('complete', 'rolled_back', 'error')

    def start_fleet_update(self, device_ids, ref, include_controller=False, with_ai=False,
                           with_hailo=False):
        """Kick off a rolling fleet update. Returns a result dict for the API.

        with_ai: each OWL also installs AI (owl_update.sh --with-ai).
        with_hailo: each OWL also sets up its Hailo and reboots (--with-hailo).

        Devices update one at a time; the first non-complete result aborts
        the remaining queue so a bad ref can't roll across the whole fleet.
        The controller itself (include_controller) always goes last so it
        keeps orchestrating while OWLs update.
        """
        ref = str(ref or '')
        if not re.match(self.UPDATE_REF_PATTERN, ref) or '..' in ref:
            return {'success': False, 'error': f'invalid ref: {ref!r}'}
        if not self.mqtt_connected or not self.mqtt_client:
            return {'success': False, 'error': 'MQTT not connected'}

        with self.mqtt_lock:
            connected = [oid for oid, s in self.owls_state.items() if s.get('connected', False)]
        if device_ids == 'all':
            targets = sorted(connected)
        else:
            targets = [str(d) for d in device_ids]
            unknown = [d for d in targets if d not in connected]
            if unknown:
                return {'success': False, 'error': f"not connected: {', '.join(unknown)}"}
        if not targets and not include_controller:
            return {'success': False, 'error': 'no devices to update'}

        with self.fleet_update_lock:
            if self.fleet_update['active']:
                return {'success': False, 'error': 'fleet update already in progress'}
            self.fleet_update = {
                'active': True,
                'ref': ref,
                'queue': list(targets),
                'current': '',
                'include_controller': bool(include_controller),
                'with_ai': bool(with_ai or with_hailo),
                'with_hailo': bool(with_hailo),
                'results': {},
                'error': '',
                'started_at': int(time.time()),
                'finished_at': 0,
            }

        self._fleet_update_thread = threading.Thread(
            target=self._fleet_update_worker,
            args=(targets, ref, bool(include_controller), bool(with_ai or with_hailo), bool(with_hailo)),
            daemon=True
        )
        self._fleet_update_thread.start()
        logger.warning(f"Fleet update started: ref={ref} devices={targets} "
                       f"include_controller={include_controller} with_ai={with_ai}")
        return {'success': True, 'queued': targets, 'ref': ref, 'with_ai': bool(with_ai)}

    def _fleet_update_worker(self, targets, ref, include_controller, with_ai=False, with_hailo=False):
        aborted = False
        try:
            for device_id in targets:
                with self.fleet_update_lock:
                    self.fleet_update['current'] = device_id
                    self.fleet_update['queue'] = [d for d in self.fleet_update['queue'] if d != device_id]

                result = self._update_one_device(device_id, ref, with_ai, with_hailo)
                with self.fleet_update_lock:
                    self.fleet_update['results'][device_id] = result

                if result != 'complete':
                    logger.error(f"Fleet update aborted: {device_id} -> {result}")
                    with self.fleet_update_lock:
                        remaining = list(self.fleet_update['queue'])
                        for d in remaining:
                            self.fleet_update['results'][d] = 'aborted'
                        self.fleet_update['error'] = f'{device_id}: {result}; remaining devices skipped'
                    aborted = True
                    break

            if include_controller and not aborted:
                with self.fleet_update_lock:
                    self.fleet_update['current'] = 'controller'
                self._launch_controller_self_update(ref)
                # The self-update restarts this process — no terminal status is
                # recorded here; /api/update/status going away and coming back
                # with the new version IS the signal.
        except Exception as e:
            logger.error(f"Fleet update worker error: {e}", exc_info=True)
            with self.fleet_update_lock:
                self.fleet_update['error'] = str(e)
        finally:
            with self.fleet_update_lock:
                self.fleet_update['active'] = False
                self.fleet_update['current'] = ''
                self.fleet_update['finished_at'] = int(time.time())

    def _update_one_device(self, device_id, ref, with_ai=False, with_hailo=False):
        """Update a single OWL and wait for its terminal status.

        Returns: complete | rolled_back | error | timeout | publish_failed
        """
        request_id = str(uuid.uuid4())
        payload = {'action': 'update_software', 'ref': ref, 'request_id': request_id}
        if with_ai:
            payload['with_ai'] = True
        if with_hailo:
            payload['with_hailo'] = True
        result = self.mqtt_client.publish(f"owl/{device_id}/commands", json.dumps(payload))
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            return 'publish_failed'
        logger.info(f"Fleet update: sent update_software to {device_id} (request {request_id})")

        timeout = self.FLEET_AI_INSTALL_DEVICE_TIMEOUT if with_ai else self.FLEET_UPDATE_DEVICE_TIMEOUT
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(2.0)
            with self.mqtt_lock:
                su = self.owls_state.get(device_id, {}).get('software_update') or {}
            # Only trust statuses for OUR request — the device may still be
            # reporting a previous update's terminal state.
            if su.get('request_id') != request_id:
                continue
            status = su.get('status', '')
            if status in self.FLEET_TERMINAL_STATUSES:
                logger.info(f"Fleet update: {device_id} -> {status}")
                return status if status != 'error' else 'error'
        logger.error(f"Fleet update: {device_id} timed out after {timeout}s")
        return 'timeout'

    def _launch_controller_self_update(self, ref):
        """Update the controller itself via a transient systemd unit.

        Runs LAST. The argv must match the sudoers entry installed by
        owl_cloud_provision.sh byte-for-byte (literal up to the script args).
        """
        repo_dir = Path(__file__).resolve().parents[2]
        script = repo_dir / 'owl_update.sh'
        if not script.exists():
            logger.error(f"Controller self-update: {script} not found")
            with self.fleet_update_lock:
                self.fleet_update['results']['controller'] = 'error'
            return
        try:
            import getpass
            user = getpass.getuser()
            subprocess.Popen([
                'sudo', '-n', '/usr/bin/systemd-run',
                '--unit=owl-update', '--collect',
                '--property=RuntimeMaxSec=1800',
                f'--uid={user}', f'--gid={user}',
                '/bin/bash', str(script),
                '--unattended', '--profile', 'controller', '--ref', ref,
                '--request-id', str(uuid.uuid4()),
                '--status-file', str(repo_dir / '.update_status.json'),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.warning(f"Controller self-update launched (ref={ref}); service will restart")
            with self.fleet_update_lock:
                self.fleet_update['results']['controller'] = 'launched'
        except Exception as e:
            logger.error(f"Controller self-update failed to launch: {e}")
            with self.fleet_update_lock:
                self.fleet_update['results']['controller'] = 'error'

    def get_fleet_update_status(self):
        with self.fleet_update_lock:
            return json.loads(json.dumps(self.fleet_update))


# Create Flask app
app = Flask(__name__,
    static_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static'),
    template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates')
)

app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024  # 200MB upload limit

# Initialize controller
controller = CentralController()


def _build_support_bundle(app_report):
    """(filename, zip bytes, support email, email subject) for Save logs:
    the controller's own logs (its OWLs have no dashboard to serve theirs)."""
    from version import SystemInfo
    label = socket.gethostname()
    fleet = None
    if controller.fleet_roster is not None:
        devices, reservations = controller.fleet_roster.snapshot()
        fleet = {'devices': devices, 'reservations': reservations}
    git = SystemInfo.get_git_info() or {}
    filename, data = support_bundle.build_bundle(
        label=label, units=support_bundle.CONTROLLER_UNITS,
        version_info={'version': CONTROLLER_VERSION, 'git_branch': git.get('branch'),
                      'git_commit': git.get('commit')},
        stats={'mqtt_connected': controller.mqtt_connected,
               'owls': dict(controller.owls_state), 'fleet': fleet},
        controller_ini_path=str(controller.config_file), app_report=app_report)
    subject = f"OWL controller logs {label} {datetime.now().strftime('%d %b %Y')}"
    return filename, data, support_bundle.support_email(str(controller.config_file)), subject


app.register_blueprint(support_bundle.create_support_blueprint(
    build=_build_support_bundle, logger=logger))


def _rig_address():
    ip = controller.config.get('Network', 'static_ip', fallback='').strip()
    return None if ip in ('', 'localhost', '127.0.0.1') else ip


if controller.maps:
    app.register_blueprint(create_map_blueprint(
        controller.maps, lambda: home_dir('demo', 'CONTROLLER.ini') if DEMO else controller.config_file,
        guard=None, saved=controller.use_map_layout, address=_rig_address,
        owls=lambda: [owl for owl in list(controller.owls_state) if owl != CONTROLLER_DEVICE_ID], logger=logger))

# The AI assistant and the widgets it makes are off unless the owner switched
# them on in CONTROLLER.ini ([Agent] enable = True), and never on a factory
# unit (utils/unit_policy.py). Off means not built: the routes answer 404 and
# the page loads none of the assistant's script.
widget_manager = None
agent_engine = None


def start_agent():
    """Build the widget system and the agent engine. A failure here never
    blocks the controller."""
    global widget_manager, agent_engine
    try:
        from agent.widget_manager import WidgetManager
        widget_manager = WidgetManager(str(home_dir('agent', 'widgets')))
    except Exception as e:
        logger.warning(f"Widget system unavailable: {e}")

    try:
        from agent import ToolRegistry, AgentEngine
        registry = ToolRegistry(developer_mode=False)
        registry.discover()
        agent_engine = AgentEngine(
            tool_registry=registry,
            context={'mqtt_client': controller, 'config': controller.config, 'widget_manager': widget_manager},
            sessions_dir=str(home_dir('agent', 'sessions')),
        )
    except Exception as e:
        logger.warning(f"Agent engine unavailable: {e}")


agent_on = unit_policy.agent_enabled(controller.config)
if agent_on:
    start_agent()

# ---------------------------------------------------------------------------
# Access control — localhost (kiosk) gets everything, everyone else gets /demo
# only. Nginx sets X-Real-IP so we see the real client, not 127.0.0.1.
# Disable with DASHBOARD_OPEN=1 env var if you need laptop access.
# ---------------------------------------------------------------------------
DASHBOARD_OPEN = os.environ.get('DASHBOARD_OPEN', '').strip() in ('1', 'true', 'yes')

DEMO_PUBLIC_PREFIXES = (
    '/demo', '/models', '/api/models',
    '/api/owls', '/api/actuation', '/api/snapshot/',
    '/shared/', '/static/',
    # Fleet registration: driven by the phone app from the rig LAN. Exact
    # path + trailing-slash prefix (not bare startswith) so an unrelated
    # future /api/fleetfoo route doesn't silently inherit public access.
    # Reserve/confirm are open like the anonymous broker; rename/DELETE
    # additionally require the per-device token minted at reserve time
    # (enforced in the routes themselves).
    '/api/fleet/',
    # Save logs from the phone app (rig screen). Open like the fleet routes:
    # on a rig LAN a token would stop nobody (reserve hands one out). The
    # bundle is redacted and one build runs at a time.
    '/api/support/bundle/',
)

DEMO_PUBLIC_EXACT = ('/api/fleet', '/api/support/bundle')


def _effective_client_ip():
    """Client IP for authorization decisions.

    X-Real-IP is client-settable, so it is only trusted when the TCP peer
    is localhost — i.e. the request came through the local nginx, which
    overwrites the header with the real client address. A direct (non-
    proxied) connection is identified by its peer address alone.
    """
    peer = request.remote_addr
    if peer in ('127.0.0.1', '::1'):
        return request.headers.get('X-Real-IP', peer)
    return peer


@app.before_request
def demo_access_guard():
    if DASHBOARD_OPEN:
        return None
    path = request.path
    if path in DEMO_PUBLIC_EXACT or any(path.startswith(p) for p in DEMO_PUBLIC_PREFIXES):
        return None
    if _effective_client_ip() in ('127.0.0.1', '::1'):
        return None
    return Response('Restricted. Visit /demo', status=403, content_type='text/plain')


@app.before_request
def agent_switch():
    """The assistant's routes do not exist where it is off."""
    if not agent_on and unit_policy.is_agent_route(request.path):
        return jsonify({'success': False, 'error': 'not_found'}), 404


def _index_page():
    return render_template('index.html', ui_mode=controller.ui_mode, agent_enabled=agent_on,
                           agent_note=unit_policy.agent_off_note())


@app.route('/shared/<path:filename>')
def shared_static(filename):
    return send_from_directory(SHARED_DIR, filename)

# Flask routes
@app.route('/')
def index():
    # The kiosk opens whichever screen in-cab_controller_setup.sh chose
    # ([WebDashboard] ui). Both stay reachable: /full and /collect.
    if controller.ui_mode == 'collect':
        return render_template('collect.html')
    return _index_page()


@app.route('/full')
def index_full():
    return _index_page()


@app.route('/collect')
def collect_page():
    return render_template('collect.html')


# ---------------------------------------------------------------------------
# Data collection screen (templates/collect.html, controller/networked/collect.py)
# ---------------------------------------------------------------------------

# Camera keys the collect screen may change on every OWL ([Camera] section).
COLLECT_CAMERA_KEYS = ('exp_compensation', 'awb_mode', 'rotation',
                       'resolution_width', 'resolution_height')


def _collect_capture_settings():
    """[Collect] capture settings (COLLECT_CAPTURE_DEFAULTS where unset):
    what the collect screen pushes to every OWL."""
    cfg = controller.config
    return capture_settings_from(
        lambda key: cfg.get('Collect', key, fallback='') if cfg.has_section('Collect') else '',
        COLLECT_CAPTURE_DEFAULTS,
        on_invalid=lambda key, raw: logger.warning(f"[Collect] {key}={raw!r} ignored"))


def _write_collect_section(values):
    """Save [Collect] keys into CONTROLLER.ini without losing its comments."""
    write_ini_section(controller.config_file, 'Collect', {k: str(v) for k, v in values.items()})
    if not controller.config.has_section('Collect'):
        controller.config.add_section('Collect')
    for key, value in values.items():
        controller.config.set('Collect', key, str(value))


def _push_capture_settings():
    return controller.send_command('all', 'set_capture_params', _collect_capture_settings())


def _collect_owls_snapshot():
    """Per-OWL rows for the screen, plus the raw states for the warnings."""
    with controller.mqtt_lock:
        states = {oid: dict(s) for oid, s in controller.owls_state.items()}
    capture_times = dict(controller.collect.last_capture_at)
    camera_restart = set(controller.collect.camera_restart)
    rows, for_warnings = [], {}
    for oid in sorted(states):
        s = states[oid]
        capture = s.get('capture') or {}
        camera = s.get('camera') or {}
        s['last_capture_at'] = capture_times.get(oid)
        for_warnings[oid] = s
        rows.append({
            'id': oid,
            'connected': bool(s.get('connected')),
            'recording': bool(s.get('image_sample_enable')),
            'paused': bool(s.get('image_sample_enable') and capture.get('paused')),
            'detection': bool(s.get('detection_enable')) or reported_spray(s)[0] == 'map',
            'saved_count': capture.get('saved_count', 0),
            'session_id': capture.get('session_id'),
            'record_mode': capture.get('record_mode'),
            'video_seconds': capture.get('video_seconds'),
            'speed_kmh': capture.get('speed_kmh'),
            'exposure_time_us': capture.get('exposure_time_us') or camera.get('exposure_time_us'),
            'analogue_gain': capture.get('analogue_gain') or camera.get('analogue_gain'),
            'colour_temperature': camera.get('colour_temperature'),
            'ground_smear_mm': capture.get('ground_smear_mm'),
            'shutter_capped': capture.get('shutter_capped'),
            'storage_free_mb': s.get('storage_free_mb'),
            'internet_ok': s.get('internet_ok'),
            'data_sessions': s.get('data_sessions') or [],
            'data_transfer': s.get('data_transfer') or {},
            'restart_required': s.get('restart_required') or (
                'rotation' if oid in camera_restart else ''),
        })
    return rows, for_warnings


@app.route('/api/collect/state')
def collect_state():
    rows, for_warnings = _collect_owls_snapshot()
    gps_fix, gps_speed = None, None
    if controller.gps_manager:
        fix = controller.gps_manager.get_state().get('fix') or {}
        gps_fix = bool(fix.get('fix_valid'))
        gps_speed = fix.get('speed_kmh')
    warnings = collect_warnings(
        for_warnings, time.monotonic(), thresholds_from_config(controller.config),
        cloud_configured=bool(controller.cloud_enable),
        gps_fix=True if gps_fix is None else gps_fix,
        run_started_at=controller.collect.started_mono,
        capture_settings=_collect_capture_settings())
    transfers = [r['data_transfer'] for r in rows
                 if (r['data_transfer'] or {}).get('status') not in (None, '', 'idle', 'complete', 'error')]
    upload_pct = (round(sum(t.get('progress', 0) for t in transfers) / len(transfers))
                  if transfers else None)
    collect = controller.collect
    return jsonify({
        'ui_mode': controller.ui_mode,
        'recording': any(r['recording'] for r in rows if r['connected']),
        # Paused at the headland: every recording OWL has stopped saving
        'paused': any(r['paused'] for r in rows if r['connected'])
                  and all(r['paused'] for r in rows if r['connected'] and r['recording']),
        'run': {'run_id': collect.run_id, 'started_at': collect.started_at,
                'metadata': collect.metadata},
        'owls': rows,
        'warnings': warnings,
        'gps': {'enabled': controller.gps_manager is not None, 'fix': gps_fix, 'speed_kmh': gps_speed},
        'cloud': {'configured': bool(controller.cloud_enable),
                  'connected': controller.cloud_connected,
                  'site': controller.cloud_device_id or None,
                  'portal_url': controller.cloud_portal_url or None,
                  'uploading_pct': upload_pct},
        'uploads': collect.upload_list(),
        'thumbs': collect.thumb_index(),
    })


@app.route('/api/collect/crops', methods=['POST'])
def collect_crops_add():
    """Add a crop from the record form's "+ Add crop". Saved straight
    away as [Collect] custom_crops; answers with the new presets."""
    data = request.get_json(silent=True) or {}
    try:
        slug, value = add_custom_crop(controller.config, data.get('name'))
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    if value is not None:
        try:
            _write_collect_section({CUSTOM_CROPS_KEY: value})
        except OSError as e:
            logger.error(f"Could not save [Collect] {CUSTOM_CROPS_KEY}: {e}")
            return jsonify({'success': False, 'error': 'Could not save the crop on the controller'}), 500
    presets = presets_from_config(controller.config)
    return jsonify({'success': True, 'crop': slug, 'presets': {k: list(v) for k, v in presets.items()}})


@app.route('/api/collect/crops/<slug>', methods=['DELETE'])
def collect_crops_remove(slug):
    """Take a farmer-added crop off the list (sessions keep their crop)."""
    value = remove_custom_crop(controller.config, slug)
    if value is None:
        return jsonify({'success': False, 'error': 'Not one of your crops'}), 404
    try:
        _write_collect_section({CUSTOM_CROPS_KEY: value})
    except OSError as e:
        logger.error(f"Could not save [Collect] {CUSTOM_CROPS_KEY}: {e}")
        return jsonify({'success': False, 'error': 'Could not save on the controller'}), 500
    presets = presets_from_config(controller.config)
    return jsonify({'success': True, 'presets': {k: list(v) for k, v in presets.items()}})


@app.route('/api/collect/config')
def collect_config():
    """Presets, capture settings and language for the screen."""
    presets = presets_from_config(controller.config)
    language = controller.config.get('Collect', 'language', fallback='en').strip().lower()
    return jsonify({
        'presets': {k: list(v) for k, v in presets.items()},
        'capture': _collect_capture_settings(),
        'language': language if language in COLLECT_LANGUAGES else 'en',
        'last_pick': load_last_pick(controller.config),
    })


@app.route('/api/collect/settings', methods=['POST'])
def collect_settings():
    """Save capture settings (and language) to [Collect] and push them live."""
    data = request.get_json(silent=True) or {}
    values = {}
    for key, raw in (data.get('capture') or {}).items():
        if key not in COLLECT_CAPTURE_DEFAULTS:
            continue
        try:
            values[key] = coerce_capture_value(key, raw)
        except (TypeError, ValueError) as e:
            return jsonify({'success': False, 'error': str(e)}), 400
    if 'language' in data:
        language = str(data['language']).strip().lower()
        if language not in COLLECT_LANGUAGES:
            return jsonify({'success': False, 'error': 'language must be en or da'}), 400
        values['language'] = language
    if not values:
        return jsonify({'success': False, 'error': 'No settings given'}), 400
    try:
        _write_collect_section({k: ini_value(v) for k, v in values.items()})
    except OSError as e:
        logger.error(f"Could not save [Collect]: {e}")
        return jsonify({'success': False, 'error': 'Could not save settings on the controller'}), 500
    if any(k in COLLECT_CAPTURE_DEFAULTS for k in values):
        _push_capture_settings()
    return jsonify({'success': True, 'capture': _collect_capture_settings()})


def _save_last_pick(metadata):
    """Remember the record modal's choices as [Collect] last_* keys (the
    kiosk browser runs incognito and forgets everything at each boot)."""
    try:
        _write_collect_section(last_pick_values(metadata))
    except OSError as e:
        logger.warning(f"Could not save the last record choices: {e}")


@app.route('/api/collect/start', methods=['POST'])
def collect_start():
    """One press of Record: detection off, capture settings, metadata
    (with a run id shared by every OWL), then recording on."""
    data = request.get_json(silent=True) or {}
    metadata = clean_session_metadata(data.get('metadata'))
    result = controller.send_command('all', 'toggle_detection', False)
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error') or 'Could not reach the OWLs'}), 503
    run_id = controller.collect.start(metadata)
    metadata['run_id'] = run_id
    _save_last_pick(metadata)
    # Kept so an OWL that reboots mid-run gets the same labels when it rejoins
    controller.desired_state.setdefault('all', {})['session_metadata'] = dict(metadata)
    controller.desired_state['all'].pop('recording_paused', None)
    _push_capture_settings()
    controller.send_command('all', 'set_session_metadata', metadata)
    result = controller.send_command('all', 'toggle_recording', True)
    if not result.get('success'):
        controller.collect.stop()
        controller.desired_state['all'].pop('session_metadata', None)
        return jsonify({'success': False, 'error': result.get('error') or 'Could not start recording'}), 503
    return jsonify({'success': True, 'run_id': run_id, 'message': result.get('message')})


@app.route('/api/collect/stop', methods=['POST'])
def collect_stop():
    result = controller.send_command('all', 'toggle_recording', False)
    if not result.get('success'):
        # The run carries on: the OWLs never heard the stop
        return jsonify({'success': False, 'error': result.get('error') or 'Could not stop recording'}), 503
    controller.collect.stop()
    controller.desired_state.setdefault('all', {}).pop('session_metadata', None)
    controller.desired_state['all'].pop('recording_paused', None)
    # Refresh each OWL's session list (also updates Noktura's manifest)
    controller.send_command('all', 'list_data_sessions')
    return jsonify({'success': True})


def _set_recording_paused(paused):
    """Pause or resume every OWL's recording (headland turns). The session
    stays open; nothing is saved while paused."""
    with controller.mqtt_lock:
        recording = any(st.get('connected') and st.get('image_sample_enable')
                        for st in controller.owls_state.values())
    if paused and not recording:
        return jsonify({'success': False, 'error': 'Nothing is recording'}), 409
    result = controller.send_command('all', 'set_recording_paused', paused)
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error') or 'Could not reach the OWLs'}), 503
    return jsonify({'success': True, 'paused': paused})


@app.route('/api/collect/pause', methods=['POST'])
def collect_pause():
    return _set_recording_paused(True)


@app.route('/api/collect/resume', methods=['POST'])
def collect_resume():
    return _set_recording_paused(False)


@app.route('/api/collect/thumb/<device_id>/<int:index>')
def collect_thumb(device_id, index):
    found = controller.collect.thumb(device_id, index)
    if not found:
        return '', 404
    seq, data = found
    response = Response(data, mimetype='image/jpeg')
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Thumb-Seq'] = str(seq)
    return response


@app.route('/api/collect/points')
def collect_points():
    try:
        after = int(request.args.get('after', 0))
    except ValueError:
        after = 0
    return jsonify(controller.collect.points_after(after))


@app.route('/api/collect/sessions/refresh', methods=['POST'])
def collect_sessions_refresh():
    return jsonify(controller.send_command('all', 'list_data_sessions'))


@app.route('/api/collect/upload', methods=['POST'])
def collect_upload():
    """Farmer-requested upload of chosen sessions to Noktura. Explicit by
    design: uploads use the rig's mobile data."""
    if not controller.cloud_enable:
        return jsonify({'success': False, 'error': 'Connect to Noktura first'}), 409
    items = (request.get_json(silent=True) or {}).get('items') or []
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'error': 'Choose at least one session'}), 400
    with controller.mqtt_lock:
        known = {oid: {d.get('session_id') for d in (s.get('data_sessions') or [])}
                 for oid, s in controller.owls_state.items()}
    valid = [i for i in items if isinstance(i, dict)
             and i.get('session_id') in known.get(str(i.get('owl')), set())]
    if not valid:
        return jsonify({'success': False, 'error': 'Those sessions are not on the OWLs'}), 400
    # Make sure Noktura's manifest has these sessions before it sees the request
    controller.send_command('all', 'list_data_sessions')
    created = controller.collect.request_uploads(valid)
    if not created:
        return jsonify({'success': True, 'requested': [], 'reason': 'already_requested'})
    controller._publish_controller_presence()
    return jsonify({'success': True, 'requested': created})


def _session_delete_block(owl_state, session_id, pending):
    """Why the collect screen must not delete this session now, or ''.
    The OWL refuses recording/uploading sessions itself; checking here too
    lets the screen say why instead of the row silently staying."""
    if not owl_state or session_id not in {d.get('session_id') for d in (owl_state.get('data_sessions') or [])}:
        return 'not_on_owl'
    current = (owl_state.get('capture') or {}).get('session_id')
    if owl_state.get('image_sample_enable') and current and (
            session_id == current or session_id.endswith('/' + current)):
        return 'recording'
    transfer = owl_state.get('data_transfer') or {}
    if (transfer.get('session_date') == session_id
            and transfer.get('status') not in (None, 'idle', 'complete', 'error')):
        return 'uploading'
    if session_id in pending:
        return 'upload_pending'
    return ''


@app.route('/api/collect/sessions/delete', methods=['POST'])
def collect_sessions_delete():
    """Delete chosen sessions from the OWLs, usually after uploading them,
    to free space. Sends delete_session to each OWL."""
    items = (request.get_json(silent=True) or {}).get('items') or []
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'error': 'Choose at least one session'}), 400
    if not controller.mqtt_connected or not controller.mqtt_client:
        return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
    with controller.mqtt_lock:
        owls = {oid: dict(s) for oid, s in controller.owls_state.items()}
    pending = {}
    for r in controller.collect.bridged_upload_requests():
        pending.setdefault(r['local_id'], set()).add(r['session_id'])
    deleted, skipped = [], []
    for item in items:
        if not isinstance(item, dict):
            continue
        owl_id, session_id = str(item.get('owl') or ''), str(item.get('session_id') or '')
        reason = _session_delete_block(owls.get(owl_id), session_id, pending.get(owl_id, set()))
        if reason:
            skipped.append({'owl': owl_id, 'session_id': session_id, 'reason': reason})
            continue
        controller.mqtt_client.publish(f'owl/{owl_id}/commands', json.dumps(
            {'action': 'delete_session', 'session_id': session_id, 'data_types': ['images']}))
        deleted.append({'owl': owl_id, 'session_id': session_id})
    return jsonify({'success': True, 'deleted': deleted, 'skipped': skipped})


@app.route('/api/collect/camera', methods=['GET'])
def collect_camera_get():
    """Current [Camera] values from the first connected OWL that has
    reported its config (asks every OWL to report it again)."""
    controller.send_command('all', 'get_config')
    with controller.mqtt_lock:
        for oid in sorted(controller.owls_state):
            s = controller.owls_state[oid]
            camera = ((s.get('config') or {}).get('config') or {}).get('Camera')
            if s.get('connected') and camera:
                return jsonify({'source': oid,
                                'camera': {k: camera.get(k) for k in COLLECT_CAMERA_KEYS + ('max_gain',)}})
    return jsonify({'source': None, 'camera': None})


@app.route('/api/collect/camera', methods=['POST'])
def collect_camera_set():
    """Camera settings for every OWL. Brightness and white balance apply
    live; resolution and rotation need an OWL restart (reported back as
    restart_required in each OWL's state)."""
    data = request.get_json(silent=True) or {}
    if data.get('action') == 'calibrate_awb':
        return jsonify(controller.send_command('all', 'calibrate_awb'))
    params = {}
    for key, raw in (data.get('params') or {}).items():
        if key not in COLLECT_CAMERA_KEYS:
            continue
        text = str(raw).strip().lower()
        try:
            if key == 'awb_mode':
                ConfigValidator.coerce_camera_live_value('awb_mode', text)
            elif key == 'exp_compensation':
                text = str(ConfigValidator.coerce_camera_live_value('exp_compensation', text))
            elif key == 'rotation':
                if text not in ConfigValidator.VALID_ROTATIONS:
                    raise ValueError('rotation must be auto, 0 or 180')
            else:
                if not 64 <= int(text) <= 4096:
                    raise ValueError(f'{key} out of range')
        except (TypeError, ValueError) as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        params[key] = text
    if 'max_gain' in (data.get('params') or {}):
        try:
            gain = coerce_capture_value('max_gain', data['params']['max_gain'])
        except (TypeError, ValueError) as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        _write_collect_section({'max_gain': gain})
        _push_capture_settings()
    restart_required = []
    if params:
        result = controller.send_command('all', 'set_config_section', {'section': 'Camera', 'params': params})
        if not result.get('success'):
            return jsonify({'success': False, 'error': result.get('error') or 'Could not reach the OWLs'}), 503
        if 'rotation' in params:
            # The OWL reads rotation only at start-up and does not flag it
            # itself: mark each OWL that had another value until it rejoins.
            with controller.mqtt_lock:
                for oid, s in controller.owls_state.items():
                    camera = ((s.get('config') or {}).get('config') or {}).get('Camera') or {}
                    current = str(camera.get('rotation', '')).strip().lower()
                    if s.get('connected') and current != params['rotation']:
                        controller.collect.camera_restart.add(oid)
                        restart_required = ['rotation']
    return jsonify({'success': True, 'applied': params, 'restart_required': restart_required})


@app.route('/api/collect/cloud/provision', methods=['POST'])
def collect_cloud_provision():
    """Connect the rig to Noktura: paste the command from the one-time
    credential page (Noktura /admin/fleet, path A). Runs the root helper."""
    from utils import cloud_provision
    data = request.get_json(silent=True) or {}
    try:
        payload = parse_provision_command(data.get('command', ''))
        payload['replace'] = data.get('replace') is True
        result = cloud_provision.provision(subprocess.run, payload,
                                           controller_ini=controller.config_file)
    except cloud_provision.CloudSiteConflict as e:
        return jsonify({'success': False, 'error': str(e), 'code': 'cloud_site_conflict',
                        'existing_site': e.existing_site}), 409
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except cloud_provision.CloudProvisionError as e:
        return jsonify({'success': False, 'error': str(e), 'detail': e.detail}), 500
    controller.reload_cloud_config()
    return jsonify({'success': True, **result})


@app.route("/api/owls")
def api_owls():
    owls = controller.get_recent_owls(ttl=8)  # Reduced TTL

    # Fleet roster overlay (no-op when the roster is empty/absent):
    # live entries gain registered/friendly_name; registered-but-offline
    # units appear as stubs instead of vanishing from the dashboard.
    roster = controller.fleet_roster
    if roster is not None and not roster.is_empty():
        try:
            registered, _reservations = roster.snapshot()
            for record in registered:
                device_id = record['device_id']
                if device_id in owls:
                    owls[device_id]['registered'] = True
                    owls[device_id]['friendly_name'] = record['name']
                else:
                    owls[device_id] = {
                        'device_id': device_id,
                        'connected': False,
                        'registered': True,
                        'friendly_name': record['name'],
                        'assigned_ip': record['assigned_ip'],
                        'last_seen': record.get('last_confirmed') or 0,
                        # The screen says "needs a login", not just "offline"
                        'needs_login': bool(controller.require_login
                                            and not record.get('login_seen')),
                    }
        except Exception as e:
            logger.error(f"Fleet overlay failed: {e}")

    fix = controller.gps_manager.get_state()['fix'] if controller.gps_manager else {}
    return jsonify({
        "mqtt_connected": controller.mqtt_connected,
        "gps": {"fix": bool(fix.get('fix_valid')), "speed_kmh": fix.get('speed_kmh')},
        # Cloud (Noktura) link — fleet-level, independent of per-OWL online state
        "cloud_enabled": controller.cloud_enable,
        "cloud_connected": controller.cloud_connected,
        "cloud_device_id": controller.cloud_device_id,
        "cloud_portal_url": controller.cloud_portal_url,
        # Set when [MQTT] require_login = True could not be applied
        "login_error": controller.login_error,
        "owls": owls,
    })


# ---------------------------------------------------------------------------
# Fleet registration API — used by the phone app to add OWLs to this rig.
# All state lives in FleetRoster (config/fleet.json); these routes are thin.
# ---------------------------------------------------------------------------

def _fleet_unavailable():
    return jsonify({'success': False,
                    'error': 'Fleet roster unavailable on this controller'}), 503


def _fleet_mutation_authorized(device_id):
    """Rename/remove need the bearer token minted at reserve time.

    The kiosk (localhost) is always allowed — that's the farmer's recovery
    path when the phone that reserved a device is gone.
    """
    if _effective_client_ip() in ('127.0.0.1', '::1'):
        return True
    record = controller.fleet_roster.get(device_id)
    token = request.headers.get('X-Fleet-Token', '')
    expected = (record or {}).get('token', '')
    return bool(expected) and secrets.compare_digest(token, expected)


@app.route('/api/fleet')
def api_fleet():
    if controller.fleet_roster is None:
        return _fleet_unavailable()
    devices, reservations, _unregistered = controller.get_fleet_view()
    network_cfg = controller.config
    return jsonify({
        'success': True,
        'controller': {
            'device_id': CONTROLLER_DEVICE_ID,
            'version': CONTROLLER_VERSION,
            'contract_version': APP_CONTRACT_VERSION,
            'controller_ip': controller.fleet_roster.controller_ip,
            'gateway': controller.fleet_roster.gateway,
            'broker_port': network_cfg.getint('MQTT', 'broker_port', fallback=1883),
            'mqtt_connected': controller.mqtt_connected,
            # True: an OWL joining this rig must be given the broker_password
            # from /api/fleet/reserve, or the broker will refuse it
            'login_required': bool(controller.require_login),
        },
        'devices': devices,
        'reservations': reservations,
    })


@app.route('/api/fleet/reserve', methods=['POST'])
def api_fleet_reserve():
    if controller.fleet_roster is None:
        return _fleet_unavailable()
    data = request.get_json(silent=True) or {}
    try:
        _devices, _reservations, live_unregistered = controller.get_fleet_view()
        record = controller.fleet_roster.reserve(
            name=data.get('name'), live_ids=live_unregistered)
    except FleetPersistenceError as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    except FleetRosterError as e:
        return jsonify({'success': False, 'error': str(e)}), 409
    roster = controller.fleet_roster
    # Its broker login (3.30). The app passes broker_password on to the OWL
    # in /setup/api/controller/join. A controller without the helper makes
    # none; that only matters on a rig that asks for one.
    broker_password = controller.issue_broker_login(record['device_id'])
    if broker_password is None and controller.require_login:
        try:
            roster.remove(record['device_id'])
        except FleetRosterError:
            pass
        return jsonify({'success': False, 'error_code': 'login_not_made',
                        'error': 'No login made. On the controller run: '
                                 'sudo bash ~/owl/tools/ce_hardening_setup.sh --controller'}), 503
    return jsonify({
        'success': True,
        'broker_password': broker_password,
        'device_id': record['device_id'],
        'number': record['number'],
        'assigned_ip': record['assigned_ip'],
        'gateway': roster.gateway,
        'subnet_prefix': roster.subnet_prefix,
        'broker_ip': roster.controller_ip,
        'broker_port': controller.config.getint('MQTT', 'broker_port', fallback=1883),
        'controller_ip': roster.controller_ip,
        'expires_at': record['expires_at'],
        'reservation_ttl_s': RESERVATION_TTL_S,
        # Bearer token for rename/remove of this device from the phone;
        # store it with the saved rig — it is never shown again
        'fleet_token': record['token'],
    }), 201


@app.route('/api/fleet/confirm/<device_id>', methods=['POST'])
def api_fleet_confirm(device_id):
    if controller.fleet_roster is None:
        return _fleet_unavailable()
    data = request.get_json(silent=True) or {}
    try:
        record = controller.fleet_roster.confirm(
            device_id, observed_ip=data.get('observed_ip'))
    except FleetPersistenceError as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    except FleetRosterError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    return jsonify({'success': True, 'device': record})


@app.route('/api/fleet/<device_id>', methods=['PATCH'])
def api_fleet_rename(device_id):
    if controller.fleet_roster is None:
        return _fleet_unavailable()
    if not _fleet_mutation_authorized(device_id):
        return jsonify({'success': False,
                        'error': 'Missing or invalid fleet token'}), 403
    data = request.get_json(silent=True) or {}
    try:
        record = controller.fleet_roster.rename(device_id, data.get('name'))
    except FleetPersistenceError as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    except FleetRosterError as e:
        code = 404 if 'Unknown device' in str(e) else 400
        return jsonify({'success': False, 'error': str(e)}), code
    return jsonify({'success': True, 'device': record})


@app.route('/api/fleet/<device_id>', methods=['DELETE'])
def api_fleet_remove(device_id):
    if controller.fleet_roster is None:
        return _fleet_unavailable()
    if not _fleet_mutation_authorized(device_id):
        return jsonify({'success': False,
                        'error': 'Missing or invalid fleet token'}), 403
    try:
        controller.fleet_roster.remove(device_id)
    except FleetPersistenceError as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    except FleetRosterError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    # Its broker login goes with it (nothing to do on a controller without one)
    controller.broker_login('remove', device_id)
    return jsonify({'success': True})


@app.route('/api/health')
def health_check():
    return jsonify({
        'status': 'healthy',
        'mqtt_connected': controller.mqtt_connected,
        'owl_count': len(controller.owls_state),
        'uptime': time.time()
    })


@app.route('/api/command', methods=['POST'])
def send_command():
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'No data'}), 400

        device_id = data.get('device_id')
        action = data.get('action')
        value = data.get('value')

        if not device_id or not action:
            return jsonify({'success': False, 'error': 'Missing device_id or action'}), 400

        result = controller.send_command(device_id, action, value)

        if result['success']:
            return jsonify(result)
        else:
            return jsonify(result), (400 if result.get('refused') else 500)

    except Exception as e:
        logger.error(f"Error sending command: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/mqtt/status')
def mqtt_status():
    return jsonify({
        'connected': controller.mqtt_connected,
        'client_id': controller.client_id,
        'broker': f"{controller.broker_host}:{controller.broker_port}"
    })


@app.route('/api/update', methods=['POST'])
def start_fleet_update():
    """Rolling software update across the fleet.

    Body: {"device_ids": ["owl-1", ...] | "all",
           "ref": optional, default "latest" (the newest release tag),
           "include_controller": false}
    Devices update sequentially; the first failure aborts the rest.
    Watch progress on GET /api/update/status.
    """
    try:
        data = request.get_json(force=True, silent=True) or {}
        device_ids = data.get('device_ids', 'all')
        ref = data.get('ref') or software_update.DEFAULT_REF
        include_controller = bool(data.get('include_controller', False))
        if device_ids != 'all' and not isinstance(device_ids, list):
            return jsonify({'success': False, 'error': 'device_ids must be "all" or a list'}), 400
        result = controller.start_fleet_update(device_ids, ref, include_controller)
        return jsonify(result), (200 if result.get('success') else 400)
    except Exception as e:
        logger.error(f"Error starting fleet update: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/algorithm/set', methods=['POST'])
def set_algorithm():
    """Same contract as the standalone route. Body: {"algorithm": "gog",
    "device_id": "owl-1" | "all" (default)}. 400 with a plain reason when
    the OWL(s) cannot run it (no AI installed, no painted profile)."""
    data = request.get_json(silent=True) or {}
    algorithm = str(data.get('algorithm', '')).lower()
    if algorithm not in ConfigValidator.VALID_ALGORITHMS:
        return jsonify({'success': False, 'error': f'Invalid algorithm: {algorithm}'}), 400
    result = controller.send_command(data.get('device_id') or 'all', 'set_algorithm', algorithm)
    if result.get('success'):
        return jsonify(result)
    return jsonify(result), (400 if result.get('refused') else 500)


@app.route('/api/ai/install', methods=['POST'])
def install_ai():
    """Install AI on OWLs: a fleet update that also installs
    requirements-gog.txt (owl_update.sh --with-ai). Same path as the
    standalone route. Body: {"device_ids": ["owl-1"] | "all" (default),
    "ref": optional, default "latest" (the newest release tag)}. Progress on
    GET /api/update/status. Kiosk only (not in DEMO_PUBLIC_PREFIXES)."""
    data = request.get_json(silent=True) or {}
    device_ids = data.get('device_ids', 'all')
    if device_ids != 'all' and not isinstance(device_ids, list):
        return jsonify({'success': False, 'error': 'device_ids must be "all" or a list'}), 400
    ref = data.get('ref') or software_update.DEFAULT_REF
    result = controller.start_fleet_update(device_ids, ref, with_ai=True)
    return jsonify(result), (202 if result.get('success') else 400)


@app.route('/api/ai/setup_hailo', methods=['POST'])
def setup_hailo():
    """Set up the Hailo on OWLs: Install AI plus the Hailo driver and
    runtime, then each OWL reboots (owl_update.sh --with-hailo). Same body
    and progress as /api/ai/install. Kiosk only."""
    data = request.get_json(silent=True) or {}
    device_ids = data.get('device_ids')
    if not isinstance(device_ids, list) or not device_ids:
        return jsonify({'success': False, 'error': 'device_ids must list the OWLs to set up'}), 400
    ref = data.get('ref') or software_update.DEFAULT_REF
    result = controller.start_fleet_update(device_ids, ref, with_hailo=True)
    return jsonify(result), (202 if result.get('success') else 400)


@app.route('/api/update/status')
def fleet_update_status():
    """Fleet update progress + per-device software_update state."""
    status = controller.get_fleet_update_status()
    devices = {}
    with controller.mqtt_lock:
        for oid, state in controller.owls_state.items():
            devices[oid] = {
                'connected': state.get('connected', False),
                'ai': state.get('ai'),
                'version': state.get('version', 'unknown'),
                'git_branch': state.get('git_branch', 'unknown'),
                'git_commit': state.get('git_commit', 'unknown'),
                'software_update': state.get('software_update') or {},
            }
    return jsonify({'fleet_update': status, 'devices': devices})


@app.route('/api/greenonbrown/defaults')
def get_greenonbrown_defaults():
    defaults = {
        'exg_min': {'value': 25, 'min': 0, 'max': 255, 'step': 1, 'label': 'ExG Min'},
        'exg_max': {'value': 200, 'min': 0, 'max': 255, 'step': 1, 'label': 'ExG Max'},
        'hue_min': {'value': 39, 'min': 0, 'max': 179, 'step': 1, 'label': 'Hue Min'},
        'hue_max': {'value': 83, 'min': 0, 'max': 179, 'step': 1, 'label': 'Hue Max'},
        'saturation_min': {'value': 50, 'min': 0, 'max': 255, 'step': 1, 'label': 'Saturation Min'},
        'saturation_max': {'value': 220, 'min': 0, 'max': 255, 'step': 1, 'label': 'Saturation Max'},
        'brightness_min': {'value': 60, 'min': 0, 'max': 255, 'step': 1, 'label': 'Brightness Min'},
        'brightness_max': {'value': 190, 'min': 0, 'max': 255, 'step': 1, 'label': 'Brightness Max'},
        'min_detection_area': {'value': 10, 'min': 1, 'max': 1000, 'step': 1, 'label': 'Min Detection Area'}
    }
    return jsonify(defaults)


@app.route('/api/config', methods=['GET'])
def get_config_generic():
    """Return config from first connected OWL (widget API)."""
    cfg = controller.owl_config
    if cfg is None:
        # Trigger a config request from first connected OWL
        for device_id, state in controller.owls_state.items():
            if state.get('connected'):
                controller.send_command(device_id, 'get_config')
                break
        return jsonify({'success': False, 'error': 'Config not yet available'}), 503
    config_data = cfg.get('config', cfg) if isinstance(cfg, dict) else cfg
    return jsonify({'success': True, 'config': config_data})


@app.route('/api/config/<device_id>', methods=['GET'])
def get_device_config(device_id):
    """Fetch full config from a device via MQTT"""
    try:
        config_data = controller.request_device_config(device_id, timeout=3.0)
        if config_data:
            return jsonify({'success': True, **config_data})
        else:
            return jsonify({'success': False, 'error': f'Timeout waiting for config from {device_id}'}), 504
    except Exception as e:
        logger.error(f"Error getting config for {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


def _protected_pin_rejection(device_id, section, params):
    """400 response when `params` would put a relay, LED or switch on a pin
    the target OWL's own GPS hardware uses (its published protected_pins).
    None when the change is fine. The OWL refuses it too; checking here gives
    the farmer the reason instead of a silent refusal."""
    protected = {}
    with controller.mqtt_lock:
        if device_id == 'all':
            states = [st for st in controller.owls_state.values() if st.get('connected')]
        else:
            states = [controller.owls_state.get(device_id) or {}]
        for state in states:
            for pin, why in (state.get('protected_pins') or {}).items():
                protected[int(pin)] = why
    blocked = ConfigValidator.protected_pin_errors({section: params}, protected)
    if not blocked:
        return None
    return jsonify({'success': False,
                    'error': ConfigValidator.format_protected_pin_errors(blocked),
                    'rejected': blocked}), 400


@app.route('/api/config/<device_id>', methods=['POST'])
def push_device_config(device_id):
    """Push section changes to a device"""
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'No data'}), 400

        section = data.get('section')
        params = data.get('params', {})

        if not section or not params:
            return jsonify({'success': False, 'error': 'Missing section or params'}), 400

        rejection = _protected_pin_rejection(device_id, section, params)
        if rejection:
            return rejection

        result = controller.send_command(device_id, 'set_config_section', {
            'section': section,
            'params': params
        })
        return jsonify(result)

    except Exception as e:
        logger.error(f"Error pushing config to {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/config/<device_id>/save', methods=['POST'])
def save_device_config(device_id):
    """Tell a device to save its config to disk"""
    try:
        data = request.json or {}
        result = controller.send_command(device_id, 'save_config', {
            'filename': data.get('filename'),
            'name': data.get('name'),
            'notes': data.get('notes'),
        })
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error saving config on {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/presets')
def list_presets():
    """List local preset INI files"""
    presets = controller.list_local_presets()
    return jsonify({'success': True, 'presets': presets})


@app.route('/api/presets/<name>')
def get_preset(name):
    """Read a preset as JSON"""
    # Ensure filename ends with .ini
    if not name.endswith('.ini'):
        name = name + '.ini'

    data = controller.read_preset(name)
    if data:
        return jsonify({'success': True, **data})
    else:
        return jsonify({'success': False, 'error': f'Preset not found: {name}'}), 404


@app.route('/api/presets/push/<device_id>', methods=['POST'])
def push_preset_to_device(device_id):
    """Push a preset config to a device section by section"""
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'No data'}), 400

        preset_name = data.get('preset')
        if not preset_name:
            return jsonify({'success': False, 'error': 'Missing preset name'}), 400

        if not preset_name.endswith('.ini'):
            preset_name = preset_name + '.ini'

        preset_data = controller.read_preset(preset_name)
        if not preset_data:
            return jsonify({'success': False, 'error': f'Preset not found: {preset_name}'}), 404

        # Push each section to the device
        sections_pushed = 0
        for section, params in preset_data['config'].items():
            controller.send_command(device_id, 'set_config_section', {
                'section': section,
                'params': params
            })
            sections_pushed += 1

        return jsonify({
            'success': True,
            'message': f'Pushed {sections_pushed} sections from {preset_name} to {device_id}'
        })

    except Exception as e:
        logger.error(f"Error pushing preset to {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/sensitivity/presets', methods=['GET'])
def get_sensitivity_presets():
    """Get sensitivity presets from connected OWL state."""
    try:
        if not controller:
            return jsonify({'success': False, 'error': 'Controller not initialized'}), 500

        # Get presets from the first connected OWL's state
        presets = []
        active = 'medium'
        for device_id, state in controller.owls_state.items():
            presets = state.get('sensitivity_presets', [])
            active = state.get('sensitivity_level', 'medium')
            break  # Use first OWL

        return jsonify({
            'success': True,
            'presets': presets,
            'active': active
        })
    except Exception as e:
        logger.error(f"Error getting sensitivity presets: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/config/library', methods=['GET'])
def list_config_library():
    """List all config files (presets + custom saved) — mirrors standalone /api/config/list"""
    try:
        config_dir = home_dir('config')
        configs = []
        protected = ['GENERAL_CONFIG.ini', 'CONTROLLER.ini']

        if config_dir.exists():
            for f in sorted(config_dir.glob('*.ini')):
                # Skip device-resident geometry and *_TEMPLATE.ini docs — neither is a
                # selectable detection config.
                if f.name == GEOMETRY_FILE or f.name.endswith('_TEMPLATE.ini'):
                    continue
                stat = f.stat()
                meta = parse_config_meta(f)
                configs.append({
                    'name': f.name,
                    'path': f'config/{f.name}',
                    'size': stat.st_size,
                    'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    'is_default': f.name in protected,
                    'display_name': meta.get('display_name', ''),
                    'notes': meta.get('notes', ''),
                    'created': meta.get('created', ''),
                })

        # Sort: defaults first, then by modified descending
        configs.sort(key=lambda x: (not x['is_default'], x['name']))

        return jsonify({'success': True, 'configs': configs})
    except Exception as e:
        logger.error(f"Error listing config library: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/config/library', methods=['POST'])
def save_to_config_library():
    """Save config to controller's local filesystem — mirrors standalone POST /api/config"""
    try:
        data = request.json
        if not data or 'config' not in data:
            return jsonify({'success': False, 'error': 'No config data provided'}), 400

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        display_name = (data.get('name') or '').strip()
        notes = (data.get('notes') or '').strip()

        # Update-in-place: an explicit overwrite_filename targets an existing file
        # verbatim (keeps its name). Otherwise build <safe-name>_<timestamp>.ini.
        overwrite = (data.get('overwrite_filename') or '').strip()
        if overwrite:
            safe_name = overwrite if overwrite.endswith('.ini') else overwrite + '.ini'
            # Confine overwrite to config/ — reject any path traversal.
            if safe_name != os.path.basename(safe_name):
                return jsonify({'success': False, 'error': 'Invalid config filename'}), 400
        else:
            safe_name = build_config_filename(display_name, data.get('filename'), timestamp)

        config_dir = home_dir('config')
        new_config_path = config_dir / safe_name

        # Don't allow overwriting protected/infrastructure configs
        protected = ['GENERAL_CONFIG.ini', 'CONTROLLER.ini', GEOMETRY_FILE]
        if safe_name in protected:
            return jsonify({
                'success': False,
                'error': f'Cannot overwrite default config "{safe_name}". Choose a different name.'
            }), 400

        # Build and write config (same as standalone). Geometry is device-resident
        # in GEOMETRY.ini — strip it so named configs never carry/overwrite it.
        config = configparser.ConfigParser()
        config.optionxform = str

        new_config = strip_geometry_keys(data['config'])
        # Legacy px min-area key never round-trips into new files (percent is canonical)
        new_config = strip_legacy_min_area(new_config)
        new_config = strip_unit_settings(new_config)
        new_config.pop('Meta', None)  # never round-trip [Meta]; re-stamped below
        for section, options in new_config.items():
            if not config.has_section(section):
                config.add_section(section)
            for key, value in options.items():
                config.set(section, key, str(value))

        # Stamp human-readable metadata authoritatively. On an update-in-place the
        # existing name/notes/created are preserved when not resupplied.
        stamp_config_meta(config, display_name, notes,
                          existing_path=new_config_path if overwrite else None)

        # Atomic write — survives power loss mid-write.
        atomic_write_config(new_config_path, config.write)

        logger.info(f"Config saved to library: {new_config_path}")

        return jsonify({
            'success': True,
            'message': f'Saved as {display_name or safe_name}',
            'filename': safe_name,
            'relative_path': f'config/{safe_name}'
        })

    except Exception as e:
        logger.error(f"Error saving to config library: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/config/library/<name>', methods=['DELETE'])
def delete_from_config_library(name):
    """Delete a custom config from library — mirrors standalone /api/config/delete"""
    try:
        protected = ['GENERAL_CONFIG.ini', 'CONTROLLER.ini', GEOMETRY_FILE]
        if name in protected or name.endswith('_TEMPLATE.ini'):
            return jsonify({'success': False, 'error': 'Cannot delete default configs'}), 400

        config_dir = home_dir('config')
        config_path = config_dir / name

        # Security: only allow files in config directory
        if not config_path.resolve().parent == config_dir.resolve():
            return jsonify({'success': False, 'error': 'Invalid path'}), 400

        if not config_path.exists():
            return jsonify({'success': False, 'error': 'Config not found'}), 404

        config_path.unlink()
        logger.info(f"Deleted config from library: {name}")

        return jsonify({'success': True, 'message': f'Deleted {name}'})
    except Exception as e:
        logger.error(f"Error deleting config: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/config/<device_id>/set-active', methods=['POST'])
def set_device_active_config(device_id):
    """Tell an OWL to set its active_config.txt — uses existing set_active_config MQTT handler"""
    try:
        data = request.json or {}
        config_path = data.get('config')
        if not config_path:
            return jsonify({'success': False, 'error': 'No config path specified'}), 400

        result = controller.send_command(device_id, 'set_active_config', config_path)
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error setting active config on {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/geometry/<device_id>', methods=['POST'])
def set_device_geometry(device_id):
    """Apply mount geometry (crop edges + actuation band) to an OWL, or to 'all'.

    persist=false → live only (set_config_section); persist=true → write GEOMETRY.ini
    on the device(s) via save_geometry.
    """
    try:
        data = request.json or {}
        params = data.get('params') or {}
        persist = bool(data.get('persist'))
        if not params:
            return jsonify({'success': False, 'error': 'No geometry params'}), 400

        if persist:
            result = controller.send_command(device_id, 'save_geometry', {'params': params})
        else:
            # Split into the two sections the OWL expects.
            cam = {k: v for k, v in params.items() if k.startswith('crop_')}
            sysp = {k: v for k, v in params.items() if k.startswith('actuation_')}
            if cam:
                controller.send_command(device_id, 'set_config_section',
                                        {'section': 'Camera', 'params': cam})
            if sysp:
                controller.send_command(device_id, 'set_config_section',
                                        {'section': 'System', 'params': sysp})
            result = {'success': True}
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error setting geometry on {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/preview-mode/<device_id>', methods=['POST'])
def set_device_preview_mode(device_id):
    """Toggle the OWL's preview stream between 'full' (uncropped) and 'cropped'."""
    try:
        mode = (request.json or {}).get('mode', 'cropped')
        result = controller.send_command(device_id, 'set_preview_mode', {'mode': mode})
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error setting preview mode on {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/owl/<device_id>/restart', methods=['POST'])
def restart_owl(device_id):
    """Send restart_service command to an OWL"""
    try:
        result = controller.send_command(device_id, 'restart_service')
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error restarting {device_id}: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


def _resolve_owl_host(device_id):
    """Get the best host for an OWL: static IP from MQTT state, fallback to .local mDNS.

    Rejects localhost/loopback — those mean the OWL hasn't configured its
    real static_ip in CONTROLLER.ini yet.
    """
    _LOOPBACK = {'localhost', '127.0.0.1', '::1', ''}
    with controller.mqtt_lock:
        state = controller.owls_state.get(device_id, {})
    ip = (state.get('static_ip') or '').strip()
    if ip and ip not in _LOOPBACK:
        return ip
    return f"{device_id}.local"


@app.route('/api/snapshot/<device_id>')
def snapshot_proxy(device_id):
    """Proxy single JPEG frame from OWL device (95% quality)."""
    device_id = device_id.replace('_', '-')
    host = _resolve_owl_host(device_id)
    snapshot_url = f"https://{host}/latest_frame.jpg"
    try:
        r = requests.get(snapshot_url, timeout=5, verify=False)
        if r.status_code != 200:
            logger.error(f"Failed to get snapshot from {device_id} at {host} (Status: {r.status_code})")
            return f"Error: Could not get snapshot from {device_id}.", 502
        return Response(r.content, mimetype='image/jpeg')
    except requests.exceptions.ConnectionError as e:
        logger.error(f"Connection error getting snapshot from {device_id} at {host}: {e}")
        return f"Error: {device_id} is offline or unreachable.", 502
    except Exception as e:
        logger.error(f"Error getting snapshot from {device_id}: {e}")
        return f"Error: An unknown error occurred.", 500


@app.route('/api/video_feed/<device_id>')
def video_feed_proxy(device_id):
    """Proxies the MJPEG stream from an OWL, ignoring SSL errors."""

    device_id = device_id.replace('_', '-')
    host = _resolve_owl_host(device_id)
    video_url = f"https://{host}/video_feed"
    logger.info(f"Proxying video feed for {device_id} from {video_url}")

    try:
        r = requests.get(video_url, stream=True, verify=False, timeout=5)

        if r.status_code != 200:
            logger.error(f"Failed to get stream from {video_url} (Status: {r.status_code})")
            return f"Error: Could not connect to {device_id}.", 502

        ct = r.headers.get("Content-Type", "multipart/x-mixed-replace; boundary=frame")

        def generate():
            try:
                for chunk in r.iter_content(chunk_size=1024):
                    yield chunk
            finally:
                r.close()

        return Response(
            stream_with_context(generate()),
            content_type=ct,
            status=r.status_code,
            direct_passthrough=True,
        )

    except requests.exceptions.ConnectionError as e:
        logger.error(f"Connection error proxying {video_url}: {e}")
        return f"Error: {device_id} is offline or unreachable.", 502
    except Exception as e:
        logger.error(f"Generic error proxying {video_url}: {e}")
        return "Error: An unknown error occurred.", 500


# ---------------------------------------------------------------------------
# Actuation API routes
# ---------------------------------------------------------------------------

@app.route('/api/actuation')
def api_actuation():
    """Current actuation state: speed, computed params, coverage."""
    return jsonify(controller._actuation_state)


@app.route('/api/actuation/config', methods=['POST'])
def api_actuation_config():
    """Set the ground geometry for travel timing: spray length and the
    nozzle distance behind the camera. Applied at once, broadcast to the
    OWLs on the next pass, and saved to [Actuation] so a restart keeps it
    (until 3.27.2 a restart put both back to their defaults)."""
    data = request.json or {}
    calc = controller.actuation_calculator

    changed = {}
    for key in ('actuation_length_cm', 'offset_cm'):
        if key in data:
            try:
                changed[key] = clamp_geometry(key, data[key])
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': f'Invalid {key}'}), 400

    for key, value in changed.items():
        setattr(calc, key, value)
    if 'offset_cm' in changed:
        controller.offset_configured = True
    controller._actuation_state.update(
        actuation_length_cm=calc.actuation_length_cm, offset_cm=calc.offset_cm,
        offset_configured=controller.offset_configured)

    saved = True
    if changed:
        try:
            write_ini_section(controller.config_file, 'Actuation',
                              {k: f'{v:g}' for k, v in changed.items()})
        except OSError as e:
            saved = False
            logger.error(f"Could not save [Actuation] to {controller.config_file}: {e}")

    return jsonify({
        'success': True,
        'saved': saved,
        'actuation_length_cm': calc.actuation_length_cm,
        'offset_cm': calc.offset_cm,
        'offset_configured': controller.offset_configured,
    })


# ---------------------------------------------------------------------------
# Model Management routes
# ---------------------------------------------------------------------------

@app.route('/models')
def models_page():
    return render_template('models.html')


@app.route('/demo')
def demo_page():
    return render_template('demo.html')


@app.route('/api/models')
def list_models():
    """The library, one entry per model with its builds (utils/model_catalog.py
    groups .pt, NCNN and Hailo builds by base name)."""
    try:
        models = model_catalog.scan(UPLOADS_DIR)
        with controller.mqtt_lock:
            owl_models = {oid: set(st.get('available_models') or [])
                          for oid, st in controller.owls_state.items()}
        out = []
        for model in models:
            builds = [{'file': b.name, 'kind': b.kind, 'arch': b.arch or 'unknown',
                       'size': b.size_bytes} for b in model.builds]
            files = {b.name for b in model.builds}
            out.append({
                'name': model.name,
                'builds': builds,
                'size': model.size_bytes,
                'classes': (model.sidecar.get('classes') or None),
                'modified': datetime.fromtimestamp(
                    max(b.path.stat().st_mtime for b in model.builds)).isoformat(),
                'deployed_to': sorted(oid for oid, names in owl_models.items() if files & names),
            })
        return jsonify({'models': out})
    except Exception as e:
        logger.error(f"Error listing models: {e}")
        return jsonify({'models': [], 'error': str(e)}), 500


@app.route('/api/models/upload', methods=['POST'])
def upload_model():
    """A .pt, a model zip (NCNN or Hailo), a .hef or a labels .json into the
    library. Same route and checks as the standalone dashboard
    (model_catalog.add_upload), without a chip check: the library serves
    every chip in the fleet."""
    if 'file' not in request.files or not request.files['file'].filename:
        return jsonify({'success': False, 'error': 'No file provided'}), 400
    f = request.files['file']
    filename = secure_filename(f.filename)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(UPLOADS_DIR).free < 500 * 1024 * 1024:
        return jsonify({'success': False, 'error': 'Insufficient disk space (<500MB free)'}), 507
    tmp = UPLOADS_DIR / f'.upload-{uuid.uuid4().hex}'
    try:
        f.save(str(tmp))
        result = model_catalog.add_upload(UPLOADS_DIR, tmp, filename, write_sha=True)
        return jsonify({'success': True, **result})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Error uploading model: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        tmp.unlink(missing_ok=True)


def _deploy_plan(model, device_ids):
    """{device_id: {'files': [Build], 'multi': bool, 'note': str}} for a
    deploy: what each OWL can run (model_catalog.fleet_files). An OWL that
    does not report ai.models has older firmware: one CPU file, the old way."""
    plan = {}
    with controller.mqtt_lock:
        states = {d: dict(controller.owls_state.get(d) or {}) for d in device_ids}
    for device_id, state in states.items():
        ai = state.get('ai') if isinstance(state.get('ai'), dict) else {}
        accelerator = ai.get('accelerator')
        multi = 'models' in ai
        files = model_catalog.fleet_files(model, accelerator if multi else 'cpu')
        if not multi:
            files = [b for b in files if not b.is_hailo][:1]
        if not files and model_catalog.model_warning(model, accelerator):
            note = f'{model.name} needs a Hailo-8L version for this OWL'
        elif not files:
            chip = model_catalog.CHIP_NAMES.get(accelerator, 'CPU')
            note = f'nothing {model.name} has runs on this OWL ({chip})'
        else:
            parts = [('Hailo-8L' if b.arch == 'hailo8l' else 'Hailo-8') + ' version' if b.is_hailo
                     else 'CPU version' for b in files]
            note = ' + '.join(parts)
            storage = ai.get('model_storage') or {}
            need = sum(b.size_bytes for b in files) / 1e6
            if storage.get('budget_mb') and storage.get('used_mb', 0) + need > storage['budget_mb']:
                note = (f'not enough space ({storage["used_mb"] / 1000:.1f} of '
                        f'{storage["budget_mb"] / 1000:g} GB used)')
                files = []
        plan[device_id] = {'files': files, 'multi': multi, 'note': note}
    return plan


@app.route('/api/models/deploy', methods=['POST'])
def deploy_model():
    """Send each selected OWL the builds it can run. {"preview": true}
    returns the per-OWL plan without sending anything."""
    data = request.get_json(silent=True) or {}
    model_name = model_catalog.base_name(secure_filename(str(data.get('model_name') or '')))
    device_ids = data.get('device_ids') or []
    if not model_name or not isinstance(device_ids, list) or not device_ids:
        return jsonify({'success': False, 'error': 'Missing model_name or device_ids'}), 400
    model = model_catalog.get(model_catalog.scan(UPLOADS_DIR), model_name)
    if model is None:
        return jsonify({'success': False, 'error': f'Model not found: {model_name}'}), 404
    plan = _deploy_plan(model, device_ids)
    preview = {d: p['note'] for d, p in plan.items()}
    if data.get('preview'):
        return jsonify({'success': True, 'plan': preview})
    if not controller.mqtt_connected or not controller.mqtt_client:
        return jsonify({'success': False, 'error': 'MQTT not connected'}), 503

    static_ip = controller.config.get('Network', 'static_ip', fallback='localhost')
    sent_to = []
    for device_id, entry in plan.items():
        if not entry['files']:
            continue
        files = []
        for b in entry['files']:
            sha_path = b.path.with_name(b.name + '.sha256')
            files.append({
                'url': f'https://{static_ip}/api/models/download/{b.name}',
                'filename': f'{b.name}.zip' if b.path.is_dir() else b.name,
                'sha256': sha_path.read_text().strip() if sha_path.exists() else '',
                'is_archive': b.path.is_dir(),
                'size_bytes': b.size_bytes,
                'unpacked_bytes': b.size_bytes if b.path.is_dir() else None,
                'arch': b.arch,
            })
        if entry['multi']:
            payload = {'action': 'download_model', 'model': model.name, 'files': files}
            if model.sidecar.get('classes'):
                payload['classes'] = model.sidecar['classes']
        else:
            payload = {'action': 'download_model', **{k: files[0][k] for k in
                                                     ('url', 'filename', 'sha256', 'is_archive')}}
        result = controller.mqtt_client.publish(f'owl/{device_id}/commands', json.dumps(payload))
        if result.rc == 0:
            sent_to.append(device_id)
    logger.info(f"Deploy {model.name} sent to {len(sent_to)} OWLs: {sent_to}")
    return jsonify({'success': True, 'message': f'Deploy command sent to {len(sent_to)} OWLs',
                    'sent_to': sent_to, 'plan': preview})


@app.route('/api/models/download/<name>')
def download_model(name):
    """Serve a model file to an OWL unit for download."""
    try:
        # Security: prevent path traversal
        safe_name = secure_filename(name)
        if not safe_name:
            return jsonify({'error': 'Invalid name'}), 400

        target = UPLOADS_DIR / safe_name
        if not target.resolve().parent == UPLOADS_DIR.resolve():
            return jsonify({'error': 'Invalid path'}), 400

        if target.is_file() and target.suffix == '.pt':
            return send_from_directory(str(UPLOADS_DIR), safe_name)

        elif target.is_dir():
            # Zip NCNN directory on-the-fly
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
                for fp in sorted(target.rglob('*')):
                    if fp.is_file():
                        zf.write(fp, fp.relative_to(target))
            buf.seek(0)
            return send_file(buf, mimetype='application/zip',
                             as_attachment=True, download_name=f'{safe_name}.zip')

        else:
            return jsonify({'error': 'Model not found'}), 404

    except Exception as e:
        logger.error(f"Error downloading model {name}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/models/<name>', methods=['DELETE'])
def delete_model(name):
    """Delete a model (every build of it) from the library."""
    safe_name = model_catalog.base_name(secure_filename(name))
    if not safe_name:
        return jsonify({'success': False, 'error': 'Invalid name'}), 400
    try:
        removed = model_catalog.delete_model(UPLOADS_DIR, safe_name)
    except OSError as e:
        logger.error(f"Error deleting model: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500
    if not removed:
        return jsonify({'success': False, 'error': 'Model not found'}), 404
    logger.info(f"Model deleted: {safe_name} ({', '.join(removed)})")
    return jsonify({'success': True, 'message': f'Deleted {safe_name}'})


# Per-OWL AI routes, same paths as the standalone dashboard
def _owl_ai_command(action, needs_model=True):
    data = request.get_json(silent=True) or {}
    device_id = data.get('device_id')
    if not device_id:
        return jsonify({'success': False, 'error': 'device_id required'}), 400
    value = {k: data[k] for k in ('model', 'run_on', 'request_id') if k in data}
    if needs_model and not value.get('model'):
        return jsonify({'success': False, 'error': 'model required'}), 400
    result = controller.send_command(device_id, action, value)
    return jsonify(result), (200 if result.get('success') else 400 if result.get('refused') else 500)


@app.route('/api/ai/set_run_on', methods=['POST'])
def ai_set_run_on():
    return _owl_ai_command('set_run_on')


@app.route('/api/ai/delete_model', methods=['POST'])
def ai_delete_model():
    return _owl_ai_command('delete_model')


@app.route('/api/ai/retry_hailo', methods=['POST'])
def ai_retry_hailo():
    return _owl_ai_command('retry_hailo', needs_model=False)


# ---------------------------------------------------------------------------
# Weed painter routes (same surface as standalone so shared painter.js works)
# ---------------------------------------------------------------------------


def _painter_unavailable():
    return jsonify({'success': False,
                    'error': 'Weed painter requires OpenCV on the controller'}), 503


def _deploy_lut_profile(name, sensitivity):
    """Push a profile to every connected OWL and activate it fleet-wide.

    Uses the download_model pattern: the OWL fetches the .npz over HTTPS,
    verifies SHA256, then (apply=True) activates the profile and the lut
    algorithm atomically after the file lands.
    """
    filename = f'{name}.npz'
    path = LUT_PROFILES_DIR / filename
    sha256 = _compute_sha256(path)
    static_ip = controller.config.get('Network', 'static_ip', fallback='localhost')
    url = f'https://{static_ip}/api/painter/download/{filename}'

    payload = json.dumps({
        'action': 'download_lut_profile',
        'url': url,
        'filename': filename,
        'sha256': sha256,
        'apply': True,
        'sensitivity': sensitivity,
    })
    sent_to = []
    with controller.mqtt_lock:
        for device_id, state in controller.owls_state.items():
            if state.get('connected', False):
                controller.mqtt_client.publish(f'owl/{device_id}/commands', payload)
                sent_to.append(device_id)

    # Reconnecting OWLs get the activation re-asserted (file persists on
    # their disk, so set_lut_profile alone is enough after first deploy).
    controller.desired_state.setdefault('all', {})['lut_profile'] = name
    controller.desired_state.setdefault('all', {})['lut_sensitivity'] = sensitivity
    logger.info(f"LUT profile '{name}' deployed to {len(sent_to)} OWLs: {sent_to}")
    return sent_to


@app.route('/api/painter/session', methods=['POST'])
def painter_session_start():
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    return jsonify({'success': True, 'session_id': painter_store.new_session()})


@app.route('/api/painter/session/end', methods=['POST'])
def painter_session_end():
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    data = request.json or {}
    painter_store.end_session(str(data.get('session_id', '')))
    return jsonify({'success': True})


@app.route('/api/painter/frame', methods=['POST'])
def painter_grab_frame():
    """Freeze the selected OWL's current camera frame into the session."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    import base64
    data = request.json or {}
    session_id = str(data.get('session_id', ''))
    device_id = str(data.get('device_id', '')).replace('_', '-')
    if not device_id:
        return jsonify({'success': False, 'error': 'No OWL selected'}), 400
    host = _resolve_owl_host(device_id)
    try:
        r = requests.get(f'https://{host}/latest_frame.jpg', timeout=5, verify=False)
        if r.status_code != 200:
            return jsonify({'success': False,
                            'error': f'Could not get frame from {device_id}'}), 502
        frame = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise PainterError('Could not decode camera frame')
        frame_id = painter_store.add_frame(session_id, frame)
        return jsonify({'success': True, 'frame_id': frame_id,
                        'image': base64.b64encode(r.content).decode('ascii'),
                        'width': frame.shape[1], 'height': frame.shape[0]})
    except PainterError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except requests.exceptions.ConnectionError:
        return jsonify({'success': False,
                        'error': f'{device_id} is offline or unreachable'}), 502
    except Exception as e:
        logger.error(f"Painter frame grab failed: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/painter/session/frames', methods=['GET'])
def painter_session_frames():
    """Re-fetch a session's frozen frames (browser reload recovery)."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    import base64
    session_id = request.args.get('session_id', '')
    if not painter_store.has_session(session_id):
        return jsonify({'success': False, 'error': 'Session not found'}), 404
    frames = []
    for frame_id, frame in painter_store.list_frames(session_id):
        ok, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if ok:
            frames.append({'frame_id': frame_id,
                           'image': base64.b64encode(jpeg.tobytes()).decode('ascii'),
                           'width': frame.shape[1], 'height': frame.shape[0]})
    return jsonify({'success': True, 'frames': frames})


@app.route('/api/painter/preview', methods=['POST'])
def painter_preview():
    """Bake a LUT from the current strokes; return the spray-preview overlay."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    import base64
    data = request.json or {}
    try:
        session_id = str(data.get('session_id', ''))
        frame_id = str(data.get('frame_id', ''))
        sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
        strokes = validate_strokes(data.get('strokes', []))
        base_profile = None
        base_name = str(data.get('base_profile', '') or '').strip()
        if base_name:
            base_profile = lut_profile_manager.load(base_name)
        fg, bg = collect_class_pixels(painter_store, session_id, strokes, base_profile)
        counts = {'weed': int(fg.shape[0]), 'background': int(bg.shape[0]),
                  'required': MIN_CLASS_PIXELS}
        if fg.shape[0] == 0 or bg.shape[0] == 0:
            return jsonify({'success': True, 'overlay': None,
                            'swatch': None, 'counts': counts})
        frame = painter_store.get_frame(session_id, frame_id)
        overlay, swatch, coverage = preview_images(
            frame, fg, bg, sensitivity,
            store=painter_store, session_id=session_id)
        return jsonify({'success': True,
                        'overlay': base64.b64encode(overlay).decode('ascii'),
                        'swatch': base64.b64encode(swatch).decode('ascii'),
                        'coverage': round(coverage * 100, 1),
                        'counts': counts})
    except (PainterError, LUTProfileError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Painter preview failed: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/painter/save', methods=['POST'])
def painter_save():
    """Persist the painted profile to the library; optionally deploy fleet-wide."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    data = request.json or {}
    try:
        session_id = str(data.get('session_id', ''))
        name = str(data.get('name', '')).strip().lower()
        sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
        apply_now = bool(data.get('apply', False))
        strokes = validate_strokes(data.get('strokes', []))
        base_profile = None
        base_name = str(data.get('base_profile', '') or '').strip()
        if base_name:
            base_profile = lut_profile_manager.load(base_name)
        fg, bg = collect_class_pixels(painter_store, session_id, strokes, base_profile)
        thumb = None
        thumb_frame_id = str(data.get('thumbnail_frame_id', '') or '')
        if thumb_frame_id:
            try:
                thumb = make_thumbnail_jpeg(
                    painter_store.get_frame(session_id, thumb_frame_id))
            except PainterError:
                pass
        frames_count = len({s['frame_id'] for s in strokes})
        meta = lut_profile_manager.save(name, fg, bg, strokes=strokes,
                                        thumbnail_jpeg=thumb, frames=frames_count)
        sent_to = []
        if apply_now:
            if not controller.mqtt_connected or not controller.mqtt_client:
                return jsonify({'success': False,
                                'error': 'Saved, but MQTT not connected; '
                                         'deploy failed'}), 503
            sent_to = _deploy_lut_profile(name, sensitivity)
        return jsonify({'success': True, 'meta': meta, 'applied': apply_now,
                        'sent_to': sent_to})
    except (PainterError, LUTProfileError) as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Painter save failed: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/painter/download/<name>')
def painter_download(name):
    """Serve a LUT profile .npz to an OWL unit."""
    safe_name = secure_filename(name)
    if not safe_name or not safe_name.endswith('.npz'):
        return jsonify({'error': 'Invalid name'}), 400
    target = LUT_PROFILES_DIR / safe_name
    if not target.resolve().parent == LUT_PROFILES_DIR.resolve():
        return jsonify({'error': 'Invalid path'}), 400
    if not target.is_file():
        return jsonify({'error': 'Profile not found'}), 404
    return send_from_directory(str(LUT_PROFILES_DIR), safe_name)


@app.route('/api/painter/profiles', methods=['GET'])
def painter_profiles():
    """List library profiles + the fleet-wide active one."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    desired = controller.desired_state.get('all', {})
    active = desired.get('lut_profile', '')
    sensitivity = desired.get('lut_sensitivity', 50)
    if not active:
        # Fall back to what a connected OWL reports (controller restarted)
        for state in controller.owls_state.values():
            if state.get('connected') and state.get('lut_profile'):
                active = state['lut_profile']
                sensitivity = state.get('lut_sensitivity', 50)
                break
    return jsonify({'success': True,
                    'profiles': lut_profile_manager.list_profiles(),
                    'active': active, 'sensitivity': sensitivity})


@app.route('/api/painter/profiles/delete', methods=['POST'])
def painter_profile_delete():
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    data = request.json or {}
    name = str(data.get('name', '')).strip().lower()
    try:
        lut_profile_manager.delete(name)
        # Clean up copies on the OWLs too
        if controller.mqtt_connected and controller.mqtt_client:
            controller._broadcast_raw({'action': 'delete_lut_profile', 'name': name})
        if controller.desired_state.get('all', {}).get('lut_profile') == name:
            controller.desired_state['all'].pop('lut_profile', None)
        return jsonify({'success': True})
    except LUTProfileError as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@app.route('/api/painter/apply', methods=['POST'])
def painter_apply():
    """Deploy + activate a saved profile fleet-wide."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    data = request.json or {}
    name = str(data.get('name', '')).strip().lower()
    try:
        sensitivity = max(0, min(100, int(data.get('sensitivity', 50))))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid sensitivity'}), 400
    if not name or not lut_profile_manager.exists(name):
        return jsonify({'success': False, 'error': f'Unknown profile: {name}'}), 400
    if not controller.mqtt_connected or not controller.mqtt_client:
        return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
    sent_to = _deploy_lut_profile(name, sensitivity)
    return jsonify({'success': True, 'sent_to': sent_to})


@app.route('/api/painter/swatch')
def painter_swatch():
    """PNG swatch of the colours a saved profile sprays at a given
    sensitivity — the LUT made visible."""
    if not PAINTER_AVAILABLE:
        return _painter_unavailable()
    name = str(request.args.get('name', '')).strip().lower()
    try:
        sensitivity = max(0, min(100, int(request.args.get('sensitivity', 50))))
    except (TypeError, ValueError):
        sensitivity = 50
    try:
        lut = lut_profile_manager.load_and_bake(name, sensitivity)
        png, coverage = lut_swatch_png(lut)
        return Response(png, mimetype='image/png',
                        headers={'Cache-Control': 'no-store',
                                 'X-Coverage': f'{coverage * 100:.1f}'})
    except LUTProfileError as e:
        return jsonify({'success': False, 'error': str(e)}), 404


@app.route('/api/painter/sensitivity', methods=['POST'])
def painter_sensitivity():
    """Live fleet-wide sensitivity (config tab, LUT mode)."""
    data = request.json or {}
    try:
        sensitivity = max(0, min(100, int(data.get('value', 50))))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid sensitivity'}), 400
    if not controller.mqtt_connected or not controller.mqtt_client:
        return jsonify({'success': False, 'error': 'MQTT not connected'}), 503
    controller._broadcast_raw({'action': 'set_lut_sensitivity', 'value': sensitivity})
    controller.desired_state.setdefault('all', {})['lut_sensitivity'] = sensitivity
    return jsonify({'success': True})


# ---------------------------------------------------------------------------
# Data Downloads routes
# ---------------------------------------------------------------------------


def _get_downloads_storage():
    """Calculate downloads directory storage usage."""
    used = 0
    if DOWNLOADS_DIR.exists():
        for f in DOWNLOADS_DIR.iterdir():
            if f.is_file():
                used += f.stat().st_size
    used_mb = round(used / (1024 * 1024), 1)
    return {
        'used_mb': used_mb,
        'max_mb': MAX_DOWNLOADS_SIZE_MB,
        'free_mb': round(MAX_DOWNLOADS_SIZE_MB - used_mb, 1),
        'percent': round(used_mb / MAX_DOWNLOADS_SIZE_MB * 100, 1) if MAX_DOWNLOADS_SIZE_MB > 0 else 0,
    }


@app.route('/downloads')
def downloads_page():
    return render_template('downloads.html')


@app.route('/api/downloads/sessions/<device_id>')
def api_downloads_sessions(device_id):
    """Return data_sessions from OWL state and trigger a scan."""
    try:
        # Send scan command via MQTT
        if controller.mqtt_connected and controller.mqtt_client:
            topic = f'owl/{device_id}/commands'
            payload = json.dumps({'action': 'list_data_sessions'})
            controller.mqtt_client.publish(topic, payload)

        # Return currently known sessions from state
        with controller.mqtt_lock:
            owl_state = controller.owls_state.get(device_id, {})
            sessions = owl_state.get('data_sessions', [])
            transfer = owl_state.get('data_transfer', {})

        return jsonify({
            'sessions': sessions,
            'transfer': transfer,
            'device_id': device_id,
        })
    except Exception as e:
        logger.error(f"Error fetching sessions for {device_id}: {e}")
        return jsonify({'sessions': [], 'error': str(e)}), 500


@app.route('/api/downloads/request', methods=['POST'])
def api_downloads_request():
    """Send transfer_session MQTT command to an OWL."""
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'No data'}), 400

        device_id = data.get('device_id')
        # session_id (YYYYMMDD/session_HHMMSS) preferred; session_date (YYYYMMDD) for legacy
        session_id = data.get('session_id') or data.get('session_date')
        data_types = data.get('data_types', ['images'])

        if not device_id or not session_id:
            return jsonify({'success': False, 'error': 'Missing device_id or session identifier'}), 400

        if not controller.mqtt_connected or not controller.mqtt_client:
            return jsonify({'success': False, 'error': 'MQTT not connected'}), 503

        # Pre-check quota: estimate from session data
        with controller.mqtt_lock:
            owl_state = controller.owls_state.get(device_id, {})
            sessions = owl_state.get('data_sessions', [])
            transfer_status = (owl_state.get('data_transfer') or {}).get('status', 'idle')

        # The OWL drops a second transfer while one runs (only logging it),
        # so say so here instead of reporting "sent".
        if transfer_status not in ('idle', 'complete', 'error'):
            return jsonify({'success': False,
                            'error': f'{device_id} is already transferring a session. '
                                     f'Wait for it to finish.'}), 409

        # Match by session_id first, fall back to date match
        session_info = next((s for s in sessions if s.get('session_id') == session_id), None)
        if not session_info:
            session_info = next((s for s in sessions if s.get('date') == session_id), None)
        if session_info:
            session_size_mb = session_info.get('total_size', 0) / (1024 * 1024)
            storage = _get_downloads_storage()
            if session_size_mb > storage['free_mb']:
                return jsonify({
                    'success': False,
                    'error': f"Not enough space on controller. Session is ~{session_size_mb:.0f}MB "
                             f"but only {storage['free_mb']:.0f}MB available. "
                             f"Download and remove existing files first."
                }), 507

        # Build upload URL for OWL to POST back to
        static_ip = controller.config.get('Network', 'static_ip', fallback='localhost')
        upload_url = f'https://{static_ip}/api/downloads/receive'

        topic = f'owl/{device_id}/commands'
        payload = json.dumps({
            'action': 'transfer_session',
            'session_id': session_id,
            'data_types': data_types,
            'upload_url': upload_url,
        })
        result = controller.mqtt_client.publish(topic, payload)

        if result.rc == 0:
            return jsonify({'success': True, 'message': f'Transfer command sent to {device_id}'})
        else:
            return jsonify({'success': False, 'error': 'MQTT publish failed'}), 500

    except Exception as e:
        logger.error(f"Error requesting transfer: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/downloads/receive', methods=['POST'])
def api_downloads_receive():
    """Receive ZIP data from an OWL unit."""
    try:
        device_id = request.headers.get('X-OWL-Device-ID', 'unknown')
        session_date = request.headers.get('X-OWL-Session-Date', 'unknown')

        safe_device = secure_filename(device_id) or 'unknown'
        safe_date = secure_filename(session_date) or 'unknown'
        filename = f'{safe_device}_{safe_date}.zip'

        # Check disk space
        disk = shutil.disk_usage(DOWNLOADS_DIR)
        if disk.free < 500 * 1024 * 1024:
            return jsonify({'success': False, 'error': 'Insufficient disk space (<500MB free)'}), 507

        # Check quota using Content-Length header (before reading body)
        incoming_size = request.content_length or 0
        storage = _get_downloads_storage()
        incoming_mb = incoming_size / (1024 * 1024)
        if incoming_size > 0 and storage['used_mb'] + incoming_mb > MAX_DOWNLOADS_SIZE_MB:
            return jsonify({
                'success': False,
                'error': f"Downloads storage full ({storage['used_mb']:.0f}MB / {MAX_DOWNLOADS_SIZE_MB}MB). "
                         f"Delete existing files before transferring more."
            }), 507

        DOWNLOADS_DIR.mkdir(exist_ok=True)
        save_path = DOWNLOADS_DIR / filename

        # Path traversal check
        if save_path.resolve().parent != DOWNLOADS_DIR.resolve():
            return jsonify({'success': False, 'error': 'Invalid filename'}), 400

        # Stream to disk — never load entire ZIP into memory
        written = 0
        with open(save_path, 'wb') as f:
            while True:
                chunk = request.stream.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                written += len(chunk)

        # Post-write quota check (if Content-Length was missing/wrong)
        actual_mb = written / (1024 * 1024)
        if storage['used_mb'] + actual_mb > MAX_DOWNLOADS_SIZE_MB:
            save_path.unlink(missing_ok=True)
            return jsonify({
                'success': False,
                'error': f"Downloads storage full ({storage['used_mb']:.0f}MB / {MAX_DOWNLOADS_SIZE_MB}MB). "
                         f"Delete existing files before transferring more."
            }), 507

        logger.info(f"Received download: {filename} ({written} bytes)")
        return jsonify({'success': True, 'filename': filename, 'size': written})

    except Exception as e:
        logger.error(f"Error receiving download: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/downloads/status/<device_id>')
def api_downloads_status(device_id):
    """Return data_transfer progress from OWL state."""
    with controller.mqtt_lock:
        owl_state = controller.owls_state.get(device_id, {})
        transfer = owl_state.get('data_transfer', {})
    return jsonify(transfer)


@app.route('/api/downloads/files')
def api_downloads_files():
    """List ZIP files in the downloads staging directory."""
    try:
        files = []
        if DOWNLOADS_DIR.exists():
            for f in sorted(DOWNLOADS_DIR.iterdir()):
                if f.is_file() and f.suffix == '.zip':
                    stat = f.stat()
                    files.append({
                        'filename': f.name,
                        'size': stat.st_size,
                        'modified': datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    })

        return jsonify({
            'files': files,
            'storage': _get_downloads_storage(),
        })
    except Exception as e:
        logger.error(f"Error listing downloads: {e}")
        return jsonify({'files': [], 'error': str(e)}), 500


@app.route('/api/downloads/file/<filename>')
def api_downloads_file(filename):
    """Serve a ZIP file to the browser for download."""
    try:
        safe_name = secure_filename(filename)
        if not safe_name:
            return jsonify({'error': 'Invalid filename'}), 400

        target = DOWNLOADS_DIR / safe_name
        if target.resolve().parent != DOWNLOADS_DIR.resolve():
            return jsonify({'error': 'Invalid path'}), 400

        if not target.is_file():
            return jsonify({'error': 'File not found'}), 404

        return send_from_directory(str(DOWNLOADS_DIR), safe_name, as_attachment=True)

    except Exception as e:
        logger.error(f"Error serving download {filename}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/downloads/file/<filename>', methods=['DELETE'])
def api_downloads_delete_file(filename):
    """Delete a ZIP from the downloads staging directory."""
    try:
        safe_name = secure_filename(filename)
        if not safe_name:
            return jsonify({'success': False, 'error': 'Invalid filename'}), 400

        target = DOWNLOADS_DIR / safe_name
        if target.resolve().parent != DOWNLOADS_DIR.resolve():
            return jsonify({'success': False, 'error': 'Invalid path'}), 400

        if not target.is_file():
            return jsonify({'success': False, 'error': 'File not found'}), 404

        target.unlink()
        logger.info(f"Download deleted: {safe_name}")
        return jsonify({'success': True, 'message': f'Deleted {safe_name}'})

    except Exception as e:
        logger.error(f"Error deleting download: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/downloads/delete-remote', methods=['POST'])
def api_downloads_delete_remote():
    """Send delete_session MQTT command to an OWL."""
    try:
        data = request.json
        if not data:
            return jsonify({'success': False, 'error': 'No data'}), 400

        device_id = data.get('device_id')
        session_id = data.get('session_id') or data.get('session_date')
        data_types = data.get('data_types', ['images'])

        if not device_id or not session_id:
            return jsonify({'success': False, 'error': 'Missing device_id or session identifier'}), 400

        if not controller.mqtt_connected or not controller.mqtt_client:
            return jsonify({'success': False, 'error': 'MQTT not connected'}), 503

        topic = f'owl/{device_id}/commands'
        payload = json.dumps({
            'action': 'delete_session',
            'session_id': session_id,
            'data_types': data_types,
        })
        result = controller.mqtt_client.publish(topic, payload)

        if result.rc == 0:
            return jsonify({'success': True, 'message': f'Delete command sent to {device_id}'})
        else:
            return jsonify({'success': False, 'error': 'MQTT publish failed'}), 500

    except Exception as e:
        logger.error(f"Error sending delete command: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


# ---------------------------------------------------------------------------
# GPS API routes
# ---------------------------------------------------------------------------

@app.route('/api/gps')
def api_gps():
    """Current GPS fix, connection status, and session stats."""
    if not controller.gps_manager:
        return jsonify({'connection': {'gps_enabled': False}}), 200
    return jsonify(controller.gps_manager.get_state())


@app.route('/api/gps/tracks')
def api_gps_tracks():
    """List saved GeoJSON track files."""
    if not controller.gps_manager:
        return jsonify({'tracks': []}), 200

    track_dir = controller.gps_manager.track_dir
    tracks = []
    if os.path.isdir(track_dir):
        for f in sorted(os.listdir(track_dir), reverse=True):
            if f.endswith('.geojson'):
                filepath = os.path.join(track_dir, f)
                tracks.append({
                    'filename': f,
                    'size_bytes': os.path.getsize(filepath),
                    'modified': os.path.getmtime(filepath),
                })
    return jsonify({'tracks': tracks})


@app.route('/api/gps/tracks/<filename>')
def api_gps_track_download(filename):
    """Download a saved GeoJSON track file."""
    if not controller.gps_manager:
        return jsonify({'error': 'GPS not enabled'}), 404

    track_dir = os.path.abspath(controller.gps_manager.track_dir)

    # Security: only serve files from the track directory
    filepath = os.path.abspath(os.path.join(track_dir, filename))
    if not filepath.startswith(track_dir):
        return jsonify({'error': 'Invalid path'}), 400

    if not os.path.isfile(filepath):
        return jsonify({'error': 'Track not found'}), 404

    return send_from_directory(track_dir, filename, mimetype='application/geo+json')


@app.route('/api/gps/breadcrumbs')
def api_gps_breadcrumbs():
    """Live in-memory breadcrumb points for the GPS tab map.

    Returns the recorder's current [lon, lat] buffer without touching disk.
    Frontend polls this while the GPS tab is visible to render a live polyline.
    """
    if not controller.gps_manager:
        return jsonify({'coordinates': [], 'recording': False}), 200
    recorder = controller.gps_manager.recorder
    return jsonify({
        'coordinates': recorder.coordinates,
        'recording': recorder.recording,
    })


@app.route('/api/gps/config', methods=['POST'])
def api_gps_config():
    """Update GPS config at runtime (e.g. boom_width)."""
    if not controller.gps_manager:
        return jsonify({'success': False, 'error': 'GPS not enabled'}), 400

    data = request.json or {}
    if 'boom_width' in data:
        try:
            bw = float(data['boom_width'])
            controller.gps_manager.session.boom_width_m = bw
            return jsonify({'success': True, 'boom_width_m': bw})
        except (ValueError, TypeError):
            return jsonify({'success': False, 'error': 'Invalid boom_width'}), 400

    return jsonify({'success': False, 'error': 'No valid config parameters'}), 400


# ---------------------------------------------------------------------------
# System admin routes (shutdown, fix screen, reboot)
# ---------------------------------------------------------------------------

@app.route('/api/system/shutdown', methods=['POST'])
def system_shutdown():
    """Shut down all OWLs and the controller itself."""
    try:
        # Send shutdown to all connected OWLs
        result = controller.send_command('all', 'shutdown')

        # Resolve paths to match sudoers entries (command -v in setup script)
        shutdown_bin = shutil.which('shutdown') or '/usr/sbin/shutdown'

        # Background: wait, blank screen, then shut down controller
        def _delayed_shutdown():
            time.sleep(3)
            # Best-effort screen blank (EDATEC / Pi displays)
            # bl_power is root-owned so use sudo tee
            try:
                import glob as globmod
                for bl in globmod.glob('/sys/class/backlight/*/bl_power'):
                    subprocess.run(
                        ['sudo', 'tee', bl],
                        input=b'1', stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, timeout=5
                    )
            except Exception:
                pass
            time.sleep(1)
            subprocess.Popen(
                ['sudo', shutdown_bin, 'now'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

        t = threading.Thread(target=_delayed_shutdown, daemon=True)
        t.start()

        return jsonify({
            'success': True,
            'message': 'Shutdown command sent to OWLs. Controller shutting down in ~4s.',
            'owls_notified': result.get('targets', []) if result.get('success') else []
        })
    except Exception as e:
        logger.error(f"Error initiating shutdown: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/system/fix-screen', methods=['POST'])
def system_fix_screen():
    """Reinstall EDATEC HMI3010 touchscreen firmware."""
    try:
        apt_bin = shutil.which('apt') or '/usr/bin/apt'
        result = subprocess.run(
            ['sudo', apt_bin, 'reinstall', '-y', 'ed-hmi3010-101c-firmware'],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0:
            return jsonify({
                'success': True,
                'message': 'Firmware reinstalled successfully',
                'needs_reboot': True
            })
        else:
            return jsonify({
                'success': False,
                'error': f'apt exited with code {result.returncode}',
                'stderr': result.stderr[:500]
            }), 500
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'error': 'Firmware reinstall timed out (120s)'}), 504
    except Exception as e:
        logger.error(f"Error fixing screen: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/system/reboot', methods=['POST'])
def system_reboot():
    """Reboot the controller (e.g. after firmware fix)."""
    try:
        reboot_bin = shutil.which('reboot') or '/usr/sbin/reboot'

        def _delayed_reboot():
            time.sleep(2)
            subprocess.Popen(
                ['sudo', reboot_bin],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

        t = threading.Thread(target=_delayed_reboot, daemon=True)
        t.start()

        return jsonify({'success': True, 'message': 'Rebooting in ~2s'})
    except Exception as e:
        logger.error(f"Error initiating reboot: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


# ---- Widget API routes ----

@app.route('/api/widgets')
def list_widgets():
    if widget_manager is None:
        return jsonify([])
    return jsonify(widget_manager.scan())

@app.route('/api/widgets/<widget_id>/template')
def widget_template(widget_id):
    if widget_manager is None:
        return 'Widget system not available', 404
    html = widget_manager.render(widget_id)
    if html is None:
        return 'Widget not found', 404
    return html, 200, {'Content-Type': 'text/html'}

@app.route('/api/widgets/<widget_id>/script')
def widget_script(widget_id):
    if widget_manager is None:
        return 'Widget system not available', 404
    widget = widget_manager.get(widget_id)
    if widget is None or widget.get('type') != 'custom':
        return 'Not found', 404
    script_path = widget_manager.widgets_dir / widget_id / 'script.js'
    if not script_path.exists():
        return '', 200, {'Content-Type': 'application/javascript'}
    js = script_path.read_text()
    wrapped = f'(function(OWLWidget) {{\n{js}\n}})(window.OWLWidget);'
    return wrapped, 200, {'Content-Type': 'application/javascript'}

@app.route('/api/widgets/<widget_id>/style')
def widget_style(widget_id):
    if widget_manager is None:
        return 'Widget system not available', 404
    widget = widget_manager.get(widget_id)
    if widget is None or widget.get('type') != 'custom':
        return 'Not found', 404
    style_path = widget_manager.widgets_dir / widget_id / 'style.css'
    if not style_path.exists():
        return '', 200, {'Content-Type': 'text/css'}
    css = style_path.read_text()
    scoped = f'.widget-container[data-widget-id="{widget_id}"] {{\n{css}\n}}'
    return scoped, 200, {'Content-Type': 'text/css'}

@app.route('/api/widgets/<widget_id>', methods=['DELETE'])
def delete_widget(widget_id):
    if widget_manager is None:
        return jsonify({'error': 'Widget system not available'}), 500
    success, error = widget_manager.remove(widget_id)
    if success:
        return jsonify({'status': 'ok'})
    return jsonify({'error': error}), 404


# ---- Agent API routes ----

@app.route('/api/agent/connect', methods=['POST'])
def agent_connect():
    """Validate API key and configure agent provider."""
    if agent_engine is None:
        return jsonify({'error': 'Agent engine not available'}), 500
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No JSON body'}), 400
    api_key = data.get('api_key', '').strip()
    provider = data.get('provider', 'anthropic').strip()
    if not api_key:
        return jsonify({'error': 'API key is required'}), 400
    try:
        valid = agent_engine.set_provider(api_key, provider)
        if valid:
            status = agent_engine.get_status()
            return jsonify({'status': 'connected', 'model': status.get('model')})
        return jsonify({'error': 'Invalid API key'}), 401
    except Exception as e:
        return jsonify({'error': str(e)}), 400

@app.route('/api/agent/chat', methods=['POST'])
def agent_chat():
    """Stream agent responses via SSE."""
    if agent_engine is None:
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

    def generate():
        try:
            for chunk in agent_engine.chat(session_id, chat_input):
                event_data = json.dumps({
                    'type': chunk.type,
                    'data': chunk.data if not hasattr(chunk.data, '__dict__')
                            else {'id': chunk.data.id, 'name': chunk.data.name,
                                  'arguments': chunk.data.arguments},
                })
                yield f"data: {event_data}\n\n"
            session_info = agent_engine.get_session_info(session_id)
            yield f"data: {json.dumps({'type': 'done', 'data': session_info})}\n\n"
        except Exception as e:
            logger.exception("Agent chat error")
            yield f"data: {json.dumps({'type': 'error', 'data': str(e)})}\n\n"

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})

@app.route('/api/agent/grab_frame/<device_id>')
def agent_grab_frame(device_id):
    """Grab frame from OWL device, return as base64 for agent chat."""
    import base64 as b64mod
    device_id = device_id.replace('_', '-')
    host = _resolve_owl_host(device_id)
    snapshot_url = f"https://{host}/latest_frame.jpg"
    try:
        r = requests.get(snapshot_url, timeout=5, verify=False)
        if r.status_code != 200:
            return jsonify({'error': f'Could not get frame from {device_id}'}), 502
        b64 = b64mod.b64encode(r.content).decode('ascii')
        return jsonify({'image': b64, 'device_id': device_id})
    except requests.exceptions.ConnectionError:
        return jsonify({'error': f'{device_id} is offline'}), 502
    except Exception as e:
        logger.error(f"Grab frame error for {device_id}: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/agent/status')
def agent_status():
    """Return agent connection status and token usage."""
    if agent_engine is None:
        return jsonify({'connected': False, 'provider': None, 'model': None})
    status = agent_engine.get_status()
    return jsonify(status)

@app.route('/api/agent/sessions')
def agent_sessions():
    """List saved agent sessions."""
    if agent_engine is None:
        return jsonify([])
    return jsonify(agent_engine.list_sessions())

@app.route('/api/agent/sessions/<session_id>')
def agent_session_load(session_id):
    """Load a saved session with full message history."""
    if agent_engine is None:
        return jsonify({'error': 'Agent engine not available'}), 500
    data = agent_engine.load_session(session_id)
    if data is None:
        return jsonify({'error': 'Session not found'}), 404
    return jsonify(data)

@app.route('/api/agent/sessions/<session_id>', methods=['DELETE'])
def agent_session_delete(session_id):
    """Delete a saved session."""
    if agent_engine is None:
        return jsonify({'error': 'Agent engine not available'}), 500
    deleted = agent_engine.delete_session(session_id)
    if deleted:
        return jsonify({'status': 'deleted'})
    return jsonify({'error': 'Session not found'}), 404


# ---- Config param route (widget compatibility) ----

def _coerce_value(value):
    """Smart type coercion for widget API values."""
    if isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, str):
        low = value.lower()
        if low in ('true', 'false'):
            return low == 'true'
        try:
            return int(value)
        except ValueError:
            pass
        try:
            return float(value)
        except ValueError:
            pass
    return value

@app.route('/api/config/param', methods=['POST'])
def set_config_param():
    """Set a config parameter or dispatch MQTT command."""
    try:
        data = request.get_json() or {}

        # Action dispatch (widget buttons, sendCommand)
        action = data.get('action')
        if action:
            value = data.get('value')
            result = controller.send_command('all', action, value)
            return jsonify(result)

        # Param/value mode (widget sliders, setParam)
        param = data.get('param', '')
        value = data.get('value')
        if not param or value is None:
            return jsonify({'success': False, 'error': 'param and value required'}), 400

        section = data.get('section', 'GreenOnBrown') or 'GreenOnBrown'
        typed_value = _coerce_value(value)

        rejection = _protected_pin_rejection('all', section, {param: typed_value})
        if rejection:
            return rejection

        # Always dispatch set_config_section: unlike the single-key set_config
        # action it auto-persists GreenOnBrown changes on the OWL (autosave),
        # so widget slider changes survive a reboot.
        result = controller.send_command('all', 'set_config_section',
                                          {'section': section, 'params': {param: str(typed_value)}})
        return jsonify(result)
    except Exception as e:
        logger.error(f"Error in config/param: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500


# Initialize on startup
def init_app():
    logger.info("OWL Central Controller Starting")
    if controller.ui_mode == 'collect':
        # Data collection only: detection (and so spraying) stays off on
        # every OWL, and each OWL that connects gets the capture settings.
        all_desired = controller.desired_state.setdefault('all', {})
        all_desired['detection_enable'] = False
        all_desired['capture_params'] = _collect_capture_settings()
        logger.info("Collect mode: detection held off on all OWLs")
    if DEMO:
        from controller.networked.map_demo import DemoRig
        DemoRig(controller).start()
    else:
        controller.setup_mqtt()

    # Start GPS manager if configured
    if controller.gps_manager:
        controller.gps_manager.start()

    # Start connection checker
    checker_thread = threading.Thread(target=controller.check_connections, daemon=True)
    checker_thread.start()

    # Start actuation broadcast loop
    actuation_thread = threading.Thread(target=controller._actuation_broadcast_loop, daemon=True)
    actuation_thread.start()

    threading.Thread(target=controller.collect_maps, daemon=True).start()


# Runs at import because gunicorn loads this module as `networked:app` and needs
# the controller live before the first request — it never calls main(). The cost
# is that ANY import starts a real broker connection, the GPS reader and three
# background loops, which for the test suite meant they ran for the whole pytest
# session and kept logging after pytest closed its capture streams.
# OWL_SKIP_INIT lets tests import the app without side effects; nothing in
# production sets it, so the behaviour there is unchanged.
if not os.environ.get('OWL_SKIP_INIT'):
    init_app()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8000, debug=False, threaded=True)