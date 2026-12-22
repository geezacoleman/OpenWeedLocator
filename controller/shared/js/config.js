/* ==========================================================================
   OWL Controllers - Shared Config Editor
   CONFIG_FIELD_DEFS, section/field rendering, and change tracking

   Usage: Include after utils.js. Both standalone and networked controllers
   use these definitions and functions for INI config editing.
   ========================================================================== */

/**
 * Field definitions for all INI config sections.
 * Defines type, constraints, and help text for each config parameter.
 */
const CONFIG_FIELD_DEFS = {
    'System': {
        'algorithm': { type: 'select', options: ['exhsv', 'exg', 'hsv', 'lut', 'gog', 'gog-hybrid'], help: 'Detection algorithm' },
        'input_file_or_directory': { type: 'text', help: 'Leave empty for camera input' },
        'relay_num': { type: 'select', options: ['1', '2', '4', '8', '12', '16'], help: 'Number of relays' },
        'actuation_duration': { type: 'number', step: 0.01, min: 0.01, max: 2.0, help: 'Actuation duration in seconds' },
        'delay': { type: 'number', step: 0.01, min: 0, max: 5.0, help: 'Delay before actuation' },
        'actuation_zone': { type: 'number', min: 1, max: 100, help: 'Legacy bottom-anchored zone (%). Use actuation_top/bottom instead.' },
        'actuation_top': { type: 'number', step: 0.01, min: 0, max: 1.0, help: 'Actuation band top (fraction of cropped height; 0 = top)' },
        'actuation_bottom': { type: 'number', step: 0.01, min: 0, max: 1.0, help: 'Actuation band bottom (fraction of cropped height; 1 = bottom)' },
        'on_error': { type: 'select', options: ['off', 'on'], help: 'Outputs on a fault (camera lost, control lost). off: all outputs off. on: all outputs on while detection is switched on. The fault is always shown.' }
    },
    'MQTT': {
        'enable': { type: 'boolean', help: 'Enable MQTT communication' },
        'broker_ip': { type: 'text', help: 'MQTT broker IP address' },
        'broker_port': { type: 'number', min: 1, max: 65535, help: 'MQTT broker port' },
        'require_login': { type: 'boolean', help: 'In-cab controller only: every OWL logs in to the rig with the login it got when it joined' },
        'device_id': { type: 'text', help: 'Device identifier' }
    },
    'Camera': {
        '_resolution': {
            type: 'resolution',
            options: ['1456x1088', '1280x960', '1280x720', '1024x768', '800x600', '728x544', '640x480', '416x320', '320x240'],
            help: 'Camera resolution (width x height)',
            keys: { width: 'resolution_width', height: 'resolution_height' }
        },
        'exp_compensation': { type: 'select', options: ['-4', '-3', '-2', '-1', '0', '1', '2', '3', '4'], help: 'Exposure compensation' },
        'awb_mode': { type: 'select', options: ['auto', 'daylight', 'cloudy', 'tungsten', 'fluorescent', 'indoor', 'manual'], help: 'White balance. auto (default) matches rpicam. Presets pin the colour temperature and render Arducam IMX296 red. manual uses the red/blue gains below.' },
        'awb_red_gain': { type: 'number', step: 0.05, min: 0.1, max: 8.0, help: 'Manual WB red gain. Ignored for presets. Use Calibrate white balance to fill it in.' },
        'awb_blue_gain': { type: 'number', step: 0.05, min: 0.1, max: 8.0, help: 'Manual WB blue gain. Ignored for presets. Use Calibrate white balance to fill it in.' },
        'rotation': { type: 'select', options: ['auto', '0', '180'], help: 'Image rotation. auto = upright for the Global Shutter camera, 180 for the classic enclosure (HQ/CM3 mount upside down). Restart to apply.' },
        'crop_factor_horizontal': { type: 'number', step: 0.01, min: 0, max: 0.5, help: 'Legacy symmetric horizontal crop. Use crop_left/crop_right instead.' },
        'crop_factor_vertical': { type: 'number', step: 0.01, min: 0, max: 0.5, help: 'Legacy symmetric vertical crop. Use crop_top/crop_bottom instead.' },
        'crop_left': { type: 'number', step: 0.01, min: 0, max: 0.49, help: 'Crop inset from left edge (fraction)' },
        'crop_right': { type: 'number', step: 0.01, min: 0, max: 0.49, help: 'Crop inset from right edge (fraction)' },
        'crop_top': { type: 'number', step: 0.01, min: 0, max: 0.49, help: 'Crop inset from top edge (fraction)' },
        'crop_bottom': { type: 'number', step: 0.01, min: 0, max: 0.49, help: 'Crop inset from bottom edge (fraction)' },
        'camera_type': { type: 'select', options: ['auto', 'rpi', 'usb'], help: 'Camera type (auto detects Pi camera or USB webcam)' },
        'allow_high_resolution': { type: 'boolean', help: 'Bypass the 832x640 safety clamp on Pi 3/4. Only enable if you have verified your hardware handles the target resolution.' },
        'max_gain': { type: 'select', options: ['auto', '4', '8', '16'], help: 'Gain limit while the shutter cap is active. Lower = less noise but darker images in poor light.' }
    },
    'GreenOnBrown': {
        'exg_min': { type: 'number', min: 0, max: 255 },
        'exg_max': { type: 'number', min: 0, max: 255 },
        'hue_min': { type: 'number', min: 0, max: 179 },
        'hue_max': { type: 'number', min: 0, max: 179 },
        'saturation_min': { type: 'number', min: 0, max: 255 },
        'saturation_max': { type: 'number', min: 0, max: 255 },
        'brightness_min': { type: 'number', min: 0, max: 255 },
        'brightness_max': { type: 'number', min: 0, max: 255 },
        'min_detection_area': { type: 'number', min: 1, max: 10000, help: 'Legacy min weed size in px², converted to the percent key at load and removed on save' },
        'min_detection_area_percent': { type: 'number', step: 0.001, min: 0, max: 5, help: 'Min weed size as % of the detection frame (canonical key)' },
        'invert_hue': { type: 'boolean' },
        'lut_profile': { type: 'text', help: 'Active painted LUT profile (set via the weed painter)' },
        'lut_sensitivity': { type: 'number', min: 0, max: 100, help: 'LUT detection sensitivity (higher targets more)' }
    },
    'GreenOnGreen': {
        'model_path': { type: 'text', help: 'models (pick automatically), or one model: models/weeds-v3' },
        'confidence': { type: 'number', step: 0.05, min: 0.1, max: 1.0, help: 'Detection confidence threshold' },
        'detect_classes': { type: 'text', help: 'Classes to detect (comma-separated names, empty = all). They must be classes the model has' },
        'map_classes': { type: 'text', help: 'Classes to record on the map (comma-separated names, empty = same as detect_classes). A class only listed here never switches an output' },
        'actuation_mode': { type: 'select', options: ['centre', 'zone'], help: 'centre = box centre, zone = mask pixel coverage per lane' },
        'min_detection_pixels': { type: 'number', min: 1, max: 10000, help: 'Min weed pixels in lane to trigger relay (zone mode only)' },
        'inference_resolution': { type: 'number', min: 160, max: 1280, help: 'YOLO input resolution (lower = faster)' },
        'crop_buffer_px': { type: 'number', min: 0, max: 50, help: 'Buffer around detected crop in pixels (hybrid mode)' },
        'run_on': { type: 'select', options: ['auto', 'hailo', 'cpu'], help: 'Where AI runs. auto: a Hailo version on the Hailo, otherwise the CPU version. A model\'s own .json wins.' },
        'model_storage_gb': { type: 'number', step: 0.5, min: 0.5, max: 64, help: 'Space models may use, in GB. Downloads and uploads over it are refused.' }
    },
    'DataCollection': {
        'image_sample_enable': { type: 'boolean', help: 'Enable image saving' },
        'sample_method': { type: 'select', options: ['whole', 'bbox', 'square'] },
        'sample_frequency': { type: 'number', min: 1, max: 1000 },
        'save_directory': { type: 'text', help: 'Save directory path' },
        'detection_enable': { type: 'boolean' },
        'log_fps': { type: 'boolean', help: 'Log FPS to console' },
        'camera_name': { type: 'text', help: 'Camera identifier for saved images' },
        'storage_location': { type: 'select', options: ['auto', 'usb', 'internal'], help: 'Where recordings go: auto (default; USB if present, else internal with the free-space floor), usb (drive in /media required), internal (eMMC/SD, sealed units)' },
        'internal_save_directory': { type: 'text', help: 'Recording path for internal storage mode' },
        'min_free_gb': { type: 'number', min: 1, max: 100, help: 'Internal mode: recording stops when free disk space falls below this (GB)' },
        'image_quota_gb': { type: 'number', min: 1, max: 1000, help: 'Image allowance shown on the storage bar (GB, display only)' },
        'sample_mode': { type: 'select', options: ['frames', 'distance', 'time'], help: 'Which frames are saved: every sample_frequency frames, every sample_distance_m of GPS travel, or every sample_interval_s' },
        'sample_distance_m': { type: 'number', step: 0.1, min: 0.05, max: 50, help: 'Distance mode: metres travelled between images (GPS speed x time)' },
        'sample_interval_s': { type: 'number', step: 0.1, min: 0.1, max: 60, help: 'Time mode, and distance mode without a fresh GPS speed: seconds between images' },
        'jpeg_quality': { type: 'number', min: 50, max: 100, help: 'JPEG quality of saved images' },
        'record_mode': { type: 'select', options: ['images', 'video'], help: 'images, or one video clip per recording that stops at video_max_s' },
        'video_max_s': { type: 'number', min: 5, max: 60, help: 'Video clip length limit (seconds)' },
        'shutter_cap': { type: 'boolean', help: 'Limit the shutter time so ground movement during one exposure stays under smear_limit_mm; gain rises instead. Released when GPS speed is missing.' },
        'smear_limit_mm': { type: 'number', step: 0.1, min: 0.1, max: 20, help: 'Blur limit: millimetres of ground movement per image (GPS speed x exposure)' },
        'min_speed_kmh': { type: 'number', step: 0.1, min: 0, max: 20, help: 'No still images while GPS speed is below this (km/h). 0 = never pause. Without GPS, images keep coming.' }
    },
    'Controller': {
        'controller_type': { type: 'select', options: ['none', 'ute', 'advanced', 'networked'] },
        'status_led_pin': { type: 'text', help: 'BOARD pin for status LED (1-40 or none to disable)' },
        'gps_led_pin': { type: 'text', help: 'BOARD pin for GPS LED (1-40 or none to disable)' },
        'switch_purpose': { type: 'select', options: ['recording', 'detection'], help: 'Physical switch function' },
        'switch_pin': { type: 'number', min: 1, max: 40, help: 'BOARD pin for Ute switch' },
        'detection_mode_pin_up': { type: 'number', min: 1, max: 40, help: 'BOARD pin for detection mode up' },
        'detection_mode_pin_down': { type: 'number', min: 1, max: 40, help: 'BOARD pin for detection mode down' },
        'recording_pin': { type: 'number', min: 1, max: 40, help: 'BOARD pin for recording switch' },
        'sensitivity_pin': { type: 'number', min: 1, max: 40, help: 'BOARD pin for sensitivity switch' }
    },
    'GPS': {
        'source': { type: 'select', options: ['none', 'serial', 'nrf91', 'tcp', 'gpsd'], help: 'GPS source: serial or nrf91 (CM5 carrier modem) on an OWL; serial, tcp or gpsd on the networked controller' },
        'port': { type: 'text', help: 'Serial GPS device path' },
        'baudrate': { type: 'select', options: ['4800', '9600', '19200', '38400', '57600', '115200'] },
        'enable': { type: 'boolean', help: 'Enable GPS server (networked controller)' },
        'nmea_port': { type: 'number', min: 1, max: 65535, help: 'TCP port for NMEA GPS data' },
        'boom_width': { type: 'number', step: 0.5, min: 1, max: 50, help: 'Boom width in metres' },
        'track_save_directory': { type: 'text', help: 'Directory for GPS track files' }
    },
    'Actuation': {
        'actuation_duration': { type: 'number', step: 0.01, min: 0.01, max: 5.0, help: 'Actuation duration in seconds' },
        'delay': { type: 'number', step: 0.01, min: 0, max: 5.0, help: 'Delay before actuation' },
        'actuation_length_cm': { type: 'number', min: 1, max: 100, help: 'Actuation zone length in cm' },
        'offset_cm': { type: 'number', min: 0, max: 200, help: 'Output offset from camera in cm' },
        'speed_avg_window': { type: 'number', step: 0.5, min: 1, max: 30, help: 'GPS speed averaging window in seconds' },
        'min_speed_kmh': { type: 'number', step: 0.5, min: 0.5, max: 10, help: 'Below this GPS speed the rig counts as stationary and the fixed duration and delay apply' }
    },
    'Visualisation': {
        'image_loop_time': { type: 'number', step: 0.1, min: 0.1, max: 10.0, help: 'Display loop time in seconds' }
    },
    'Network': {
        'mode': { type: 'select', options: ['dhcp', 'static', 'networked'], help: 'Network mode' },
        'static_ip': { type: 'text', help: 'Static IP address (if mode=static)' },
        'controller_ip': { type: 'text', help: 'Central controller IP address' }
    },
    'WebDashboard': {
        'port': { type: 'number', min: 1, max: 65535, help: 'Dashboard web server port' },
        'ui': { type: 'select', options: ['full', 'collect'], help: 'In-cab controller screen: full control, or data collection only' }
    },
    'Cloud': {
        'enable': { type: 'boolean', help: 'Enable cloud bridge (managed by owl_cloud_provision.sh)' },
        'broker_host': { type: 'text', help: 'Cloud MQTT broker hostname (managed by owl_cloud_provision.sh)' },
        'broker_port': { type: 'number', min: 1, max: 65535, help: 'Cloud MQTT broker TLS port' },
        'device_id': { type: 'text', help: 'Cloud platform device ID (issued at registration)' },
        'username': { type: 'text', help: 'Cloud bridge username (managed by owl_cloud_provision.sh)' },
        'ca_cert': { type: 'text', help: 'CA certificate path for the cloud broker' },
        'password_file': { type: 'text', help: 'Path to bridge password file (mode 600)' },
        'portal_url': { type: 'text', help: 'Noktura web portal base URL (optional). Enables a manage link + QR to <portal_url>/d/<device_id>' },
        'storage_host': { type: 'text', help: 'Uploads requested by the cloud are only sent to this host (blank = accept the host in the command)' }
    },
    'Tracking': {
        'tracking_enabled': { type: 'boolean', help: 'Enable weed tracking (class smoothing + crop mask persistence)' },
        'track_high_thresh': { type: 'number', min: 0.01, max: 0.5, step: 0.01, help: 'First-pass confidence threshold (lower = more detections matched)' },
        'track_low_thresh': { type: 'number', min: 0.01, max: 0.3, step: 0.01, help: 'Second-pass threshold for marginal detections' },
        'new_track_thresh': { type: 'number', min: 0.01, max: 0.5, step: 0.01, help: 'Minimum confidence to start a new track' },
        'track_buffer': { type: 'number', min: 10, max: 150, step: 5, help: 'Frames to keep lost tracks alive (higher = more persistent)' },
        'match_thresh': { type: 'number', min: 0.1, max: 0.95, step: 0.05, help: 'Match leniency (higher = tolerates more camera vibration)' },
        'track_class_window': { type: 'number', min: 1, max: 20, help: 'Frames of class history for majority vote' },
        'track_crop_persist': { type: 'number', min: 1, max: 10, help: 'Frames to persist crop mask after detection drops' },
        'detection_persist_frames': { type: 'number', min: 0, max: 15, step: 1, help: 'Frames to persist lost detections via Kalman prediction (0=disabled, 5=~0.5s)' }
    },
    'Relays': { _isRelaySection: true }
};

/**
 * Sections that require a service restart when changed.
 */
const RESTART_SECTIONS = ['MQTT', 'Network', 'WebDashboard', 'Controller'];

/**
 * Preferred display order for config sections.
 */
const SECTION_ORDER = ['System', 'Camera', 'GreenOnBrown', 'GreenOnGreen', 'Tracking', 'Actuation', 'DataCollection', 'Visualisation', 'Controller', 'Network', 'WebDashboard', 'MQTT', 'GPS', 'Cloud', 'Relays', 'Sensitivity'];

/**
 * Create a collapsible config section element.
 * @param {string} sectionName - The INI section name
 * @param {Object} sectionData - Key-value pairs for the section
 * @param {Function} onFieldChange - Callback for field changes: (event) => void
 * @returns {HTMLElement} - The section DOM element
 */
function createConfigSection(sectionName, sectionData, onFieldChange) {
    const section = document.createElement('div');
    section.className = 'config-section';

    const fieldDefs = CONFIG_FIELD_DEFS[sectionName] || {};
    const hasWarning = RESTART_SECTIONS.includes(sectionName);

    // Header
    const header = document.createElement('div');
    header.className = 'config-section-header';
    header.innerHTML = '<h3>' + sectionName +
        (hasWarning ? ' <span class="section-badge warning">Restart</span>' : '') +
        '</h3>';
    header.addEventListener('click', () => section.classList.toggle('collapsed'));

    // Body
    const body = document.createElement('div');
    body.className = 'config-section-body';

    // MQTT protection: add warning banner and lock enable field
    if (sectionName === 'MQTT') {
        const warning = document.createElement('div');
        warning.className = 'config-section-warning';
        warning.textContent = 'Changing MQTT settings may disconnect this device from the controller.';
        body.appendChild(warning);
    }

    if (fieldDefs._isRelaySection) {
        body.innerHTML = '<div class="relay-mapping"></div>';
        const rc = body.querySelector('.relay-mapping');
        Object.entries(sectionData).forEach(([key, value]) => {
            const item = document.createElement('div');
            item.className = 'relay-item';
            item.innerHTML = '<label>Relay ' + key + ':</label>' +
                '<input type="number" data-section="' + sectionName +
                '" data-key="' + key + '" value="' + value + '" min="1" max="40">';
            rc.appendChild(item);
        });
    } else {
        // Check for virtual fields (like _resolution) that combine multiple data keys
        const renderedKeys = new Set();
        Object.entries(fieldDefs).forEach(([defKey, def]) => {
            if (def && def.type === 'resolution' && def.keys) {
                const w = sectionData[def.keys.width] || '';
                const h = sectionData[def.keys.height] || '';
                body.appendChild(createConfigField(sectionName, defKey, w + 'x' + h, def));
                renderedKeys.add(def.keys.width);
                renderedKeys.add(def.keys.height);
            }
        });
        Object.entries(sectionData).forEach(([key, value]) => {
            if (renderedKeys.has(key)) return; // Already rendered as combined
            body.appendChild(createConfigField(sectionName, key, value, fieldDefs[key]));
        });
        if (sectionName === 'Camera') {
            body.appendChild(createAwbCalibrateRow());
        }
    }

    section.appendChild(header);
    section.appendChild(body);

    // Attach change listeners
    if (onFieldChange) {
        section.querySelectorAll('input, select').forEach(input => {
            // Resolution dropdown: split value and fire events for both keys
            if (input.dataset.resolutionWidth) {
                input.addEventListener('change', (e) => {
                    const parts = e.target.value.split('x');
                    if (parts.length === 2) {
                        _fireConfigChange(onFieldChange, sectionName, input.dataset.resolutionWidth, parts[0]);
                        _fireConfigChange(onFieldChange, sectionName, input.dataset.resolutionHeight, parts[1]);
                    }
                });
            } else {
                input.addEventListener('change', onFieldChange);
                input.addEventListener('input', onFieldChange);
            }
        });
    }

    return section;
}

/**
 * Create a single config field element.
 * @param {string} section - INI section name
 * @param {string} key - Config key
 * @param {*} value - Current value
 * @param {Object} [fieldDef] - Field definition from CONFIG_FIELD_DEFS
 * @returns {HTMLElement} - The field DOM element
 */
function createConfigField(section, key, value, fieldDef) {
    const field = document.createElement('div');
    field.className = 'config-field';

    // Infer type from value when no field definition exists (safety net)
    var def;
    if (fieldDef) {
        def = fieldDef;
    } else if (String(value).toLowerCase() === 'true' || String(value).toLowerCase() === 'false') {
        def = { type: 'boolean' };
    } else if (value !== '' && !isNaN(Number(value))) {
        def = { type: 'number' };
    } else {
        def = { type: 'text' };
    }
    const id = 'config-' + section + '-' + key;
    const strValue = String(value);
    let html = '';

    if (def.type === 'resolution' && def.options && def.keys) {
        // Combined resolution dropdown — sets two underlying keys
        const opts = def.options.map(o =>
            '<option value="' + o + '"' + (o === strValue ? ' selected' : '') + '>' + o + '</option>'
        ).join('');
        html = '<label for="' + id + '">Resolution</label>' +
            '<select id="' + id + '" data-section="' + section +
            '" data-key="' + key + '" data-resolution-width="' + def.keys.width +
            '" data-resolution-height="' + def.keys.height + '">' + opts + '</select>';
    } else if (def.type === 'boolean' || strValue.toLowerCase() === 'true' || strValue.toLowerCase() === 'false') {
        html = '<div class="checkbox-wrapper">' +
            '<input type="checkbox" id="' + id + '" data-section="' + section +
            '" data-key="' + key + '"' + (strValue.toLowerCase() === 'true' ? ' checked' : '') + '>' +
            '<label for="' + id + '">' + formatLabel(key) + '</label></div>';
    } else if (def.type === 'select' && def.options) {
        const opts = def.options.map(o =>
            '<option value="' + o + '"' + (String(o) === strValue ? ' selected' : '') + '>' + o + '</option>'
        ).join('');
        html = '<label for="' + id + '">' + formatLabel(key) + '</label>' +
            '<select id="' + id + '" data-section="' + section + '" data-key="' + key + '">' + opts + '</select>';
    } else if (def.type === 'number') {
        const attrs = (def.min !== undefined ? ' min="' + def.min + '"' : '') +
            (def.max !== undefined ? ' max="' + def.max + '"' : '') +
            (def.step !== undefined ? ' step="' + def.step + '"' : '');
        html = '<label for="' + id + '">' + formatLabel(key) + '</label>' +
            '<input type="number" id="' + id + '" data-section="' + section +
            '" data-key="' + key + '" value="' + value + '"' + attrs + '>';
    } else {
        html = '<label for="' + id + '">' + formatLabel(key) + '</label>' +
            '<input type="text" id="' + id + '" data-section="' + section +
            '" data-key="' + key + '" value="' + value + '">';
    }

    field.innerHTML = html;

    if (def.help) {
        const h = document.createElement('span');
        h.className = 'field-help';
        h.textContent = def.help;
        field.appendChild(h);
    }

    // Pi-version context badge for the high-res override. The text is
    // populated by the controller once it knows the connected OWL's
    // rpi_version (see decorateHighResField in shared/js/config.js callers).
    if (section === 'Camera' && key === 'allow_high_resolution') {
        const ctx = document.createElement('span');
        ctx.className = 'field-context-badge js-pi-version-context';
        ctx.dataset.deviceField = 'rpi_version';
        // Empty by default — controller fills in once heartbeat arrives.
        ctx.textContent = '';
        field.appendChild(ctx);
    }

    // Lock MQTT enable field to prevent accidental disconnection
    if (section === 'MQTT' && key === 'enable') {
        const input = field.querySelector('input');
        if (input) {
            input.disabled = true;
            field.classList.add('config-field-locked');
        }
        const note = document.createElement('span');
        note.className = 'field-help';
        note.textContent = 'Locked: disabling MQTT will disconnect this device';
        field.appendChild(note);
    }

    return field;
}

/**
 * Populate the "Detected: Pi N" badge next to the allow_high_resolution
 * checkbox. Called by each controller after a heartbeat lands with a
 * known rpi_version. No-op if the badge isn't currently rendered.
 *
 * @param {string} rpiVersion - 'rpi-3' / 'rpi-4' / 'rpi-5' / 'unknown'
 */
function setHighResContextBadge(rpiVersion) {
    var pretty;
    if (rpiVersion === 'rpi-3') pretty = 'Detected: Pi 3';
    else if (rpiVersion === 'rpi-4') pretty = 'Detected: Pi 4';
    else if (rpiVersion === 'rpi-5') pretty = 'Detected: Pi 5 (clamp does not apply)';
    else pretty = '';

    var nodes = document.querySelectorAll('.js-pi-version-context');
    for (var i = 0; i < nodes.length; i++) {
        nodes[i].textContent = pretty;
    }
}

/**
 * Get ordered section names, putting known sections first.
 * @param {Object} configData - Full config object with section keys
 * @returns {string[]} - Ordered section names
 */
/**
 * Fire a synthetic config change event for a specific section/key/value.
 * Used by resolution dropdown to split into two underlying keys.
 */
function _fireConfigChange(callback, section, key, value) {
    const fakeEvent = {
        target: {
            dataset: { section: section, key: key },
            value: value,
            type: 'select-one',
            checked: false,
            tagName: 'SELECT',
            // Handlers toggle a 'modified' class on the target; give the
            // synthetic target a no-op classList so they don't throw (a throw
            // here aborts the second key's update and the unsaved-changes flag).
            classList: { toggle: function () {} }
        }
    };
    callback(fakeEvent);
}

function getOrderedSections(configData) {
    const order = [...SECTION_ORDER];
    // Append Sensitivity_* sections at end
    Object.keys(configData).forEach(s => {
        if (!order.includes(s)) order.push(s);
    });
    // [Meta] is internal bookkeeping (display_name/notes/created), not a detection
    // setting — it is stamped by the save flow, so never show it as editable fields.
    return order.filter(s => configData[s] && s !== 'Meta');
}

/* -------------------------------------------------------------------------
   White balance calibration (Camera section)

   One tap: the OWL runs auto white balance for ~2 s, reads the gains the
   camera settled on, and locks them as awb_mode = manual so colours stay
   fixed for detection (green-heavy scenes fool auto WB toward magenta).
   The controller defines window.OWL_AWB_CALIBRATE to send the command
   (standalone: POST /api/camera/calibrate-awb; networked: send_command
   calibrate_awb to the editor's device) and feeds state into
   updateAwbReadout() from its stats/owls poll.
   ------------------------------------------------------------------------- */
// Last state seen by updateAwbReadout, so a re-rendered section shows the
// current readout immediately instead of waiting for the next poll.
let _lastAwbCamera = null;
let _lastAwbCalib = null;

function createAwbCalibrateRow() {
    const row = document.createElement('div');
    row.className = 'config-field full-width awb-calibrate-row';
    const canCalibrate = typeof window.OWL_AWB_CALIBRATE === 'function';
    const running = !!(_lastAwbCalib && _lastAwbCalib.status === 'running');
    // Static markup only; state text (which includes OWL error strings)
    // goes in via textContent below.
    row.innerHTML =
        '<label>White balance calibration</label>' +
        '<div class="awb-calibrate-controls">' +
        '<button type="button" class="btn-primary btn-lg awb-calibrate-btn"></button>' +
        '<span class="awb-readout"></span>' +
        '</div>' +
        '<span class="field-help">Hold plain white paper or a grey card in front of the camera so it fills ' +
        'the middle of the picture, then tap. The colour is measured from the card and locked, so it ' +
        'stays fixed for detection. With no card in view the automatic setting is locked.</span>';
    const btn = row.querySelector('.awb-calibrate-btn');
    btn.disabled = !canCalibrate || running;
    btn.textContent = running ? 'Calibrating' : 'Calibrate white balance';
    row.querySelector('.awb-readout').textContent =
        (_lastAwbCamera || _lastAwbCalib) ? _formatAwbReadout(_lastAwbCamera, _lastAwbCalib)
                                          : 'Waiting for camera state';
    btn.addEventListener('click', () => {
        if (typeof window.OWL_AWB_CALIBRATE !== 'function') return;
        btn.disabled = true;
        window.OWL_AWB_CALIBRATE();
    });
    return row;
}

function _formatAwbReadout(camera, calib) {
    const parts = [];
    if (calib && calib.status === 'running') {
        return 'Calibrating. Hold the card still.';
    }
    if (calib && calib.status === 'error' && calib.error) {
        parts.push('Calibration failed: ' + calib.error);
    }
    if (calib && calib.status === 'complete' && calib.method === 'card') {
        parts.push('Locked from the white card');
    }
    if (calib && calib.status === 'complete' && calib.method === 'auto') {
        parts.push('No white card seen, automatic setting locked');
    }
    if (camera && camera.awb_mode) {
        let line = 'Mode ' + camera.awb_mode;
        if (Array.isArray(camera.colour_gains) && camera.colour_gains.length >= 2) {
            line += ', gains R ' + Number(camera.colour_gains[0]).toFixed(2) +
                ' / B ' + Number(camera.colour_gains[1]).toFixed(2);
        }
        if (camera.colour_temperature) {
            line += ', about ' + Math.round(camera.colour_temperature) + ' K';
        }
        parts.push(line);
    }
    return parts.length ? parts.join('. ') : 'Camera state unavailable';
}

/**
 * Set the three WB inputs from a completed calibration and fire change
 * events so the host editor's currentConfig / modified markers follow.
 * The event carries detail.fromCalibration so the host's on-change
 * hot-apply can skip it: the OWL already holds and saved these values.
 */
function applyAwbCalibrationToFields(calib) {
    const values = {
        awb_mode: 'manual',
        awb_red_gain: calib.red_gain,
        awb_blue_gain: calib.blue_gain
    };
    Object.entries(values).forEach(([key, value]) => {
        if (value === null || value === undefined) return;
        const el = document.getElementById('config-Camera-' + key);
        if (!el) return;
        el.value = String(value);
        el.dispatchEvent(new CustomEvent('change', { bubbles: true, detail: { fromCalibration: true } }));
    });
}

/**
 * Called from the controller's state poll. camera = state.camera,
 * calib = state.awb_calibration. onComplete fires once per NEW completion:
 * the first state seen for a device (page load, editor device switch) is
 * history and only seeds the dedupe, so an old completion is never replayed
 * as a toast or written into another device's fields. deviceKey scopes the
 * dedupe (networked passes the editor's device id).
 */
const _awbSeenTs = {};

function updateAwbReadout(camera, calib, onComplete, deviceKey = 'local') {
    _lastAwbCamera = camera || null;
    _lastAwbCalib = calib || null;
    const text = _formatAwbReadout(camera, calib);
    document.querySelectorAll('.awb-readout').forEach(el => { el.textContent = text; });
    const running = !!(calib && calib.status === 'running');
    const canCalibrate = typeof window.OWL_AWB_CALIBRATE === 'function';
    document.querySelectorAll('.awb-calibrate-btn').forEach(btn => {
        btn.disabled = running || !canCalibrate;
        btn.textContent = running ? 'Calibrating' : 'Calibrate white balance';
    });
    // Hold the WB inputs while the OWL is sampling so a stray edit cannot
    // land between its apply and its save.
    ['awb_mode', 'awb_red_gain', 'awb_blue_gain'].forEach(key => {
        const el = document.getElementById('config-Camera-' + key);
        if (el) el.disabled = running;
    });
    if (!calib || !calib.updated_at) return;
    if (!(deviceKey in _awbSeenTs)) {
        _awbSeenTs[deviceKey] = calib.updated_at;
        return;
    }
    if (calib.updated_at <= _awbSeenTs[deviceKey]) return;
    if (calib.status === 'complete') {
        _awbSeenTs[deviceKey] = calib.updated_at;
        applyAwbCalibrationToFields(calib);
        if (typeof showToast === 'function') {
            showToast('White balance locked: R ' + Number(calib.red_gain).toFixed(2) +
                ' / B ' + Number(calib.blue_gain).toFixed(2), 'success');
        }
        if (typeof onComplete === 'function') onComplete(calib);
    } else if (calib.status === 'error') {
        _awbSeenTs[deviceKey] = calib.updated_at;
        if (typeof showToast === 'function') {
            showToast('White balance calibration failed: ' + (calib.error || 'unknown error'), 'error');
        }
    }
}
