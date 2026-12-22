# Configuration Files

OWL uses INI configuration files to control both detection behaviour and system infrastructure. These are split into two types: **detection config** and **infrastructure config**.

## Detection Config (GENERAL_CONFIG.ini)

`GENERAL_CONFIG.ini` is the single unified detection configuration file. It controls algorithm choice, colour thresholds, camera settings, relay wiring, data collection, tracking, and sensitivity presets -- all in one file.

`GENERAL_CONFIG.ini` and `CONTROLLER.ini` are **protected defaults** -- the dashboard won't let you overwrite or delete them. When you change settings via the dashboard, OWL creates a timestamped copy (e.g. `config_20260207_153022.ini`) and writes changes there.

### Which config is active?

`active_config.txt` contains the path to the detection config OWL loads on boot. If this file doesn't exist, OWL defaults to `config/GENERAL_CONFIG.ini`. You can change the active config from the dashboard or by editing this file directly.

### Sensitivity presets

Rather than separate config files, sensitivity presets are embedded as sections within `GENERAL_CONFIG.ini`:

| Section | Description |
|---------|-------------|
| `[Sensitivity_Low]` | Fewer false positives, may miss smaller weeds |
| `[Sensitivity_Medium]` | Good general-purpose starting point |
| `[Sensitivity_High]` | Catches more weeds, more likely to spray non-targets |

The `[Sensitivity]` section holds the `active` key (`low`, `medium`, or `high`) which determines which preset is applied. Presets only change the 9 `[GreenOnBrown]` threshold values -- hardware settings (relay count, resolution, GPIO pins) are never touched.

You can create custom presets by saving from the dashboard. Custom presets are saved as additional `[Sensitivity_*]` sections and can be deleted from the dashboard. The three built-in presets (Low/Medium/High) cannot be deleted.

### Key sections in GENERAL_CONFIG.ini

| Section | What it controls |
|---------|-----------------|
| `[System]` | Algorithm selection, relay count, actuation timing |
| `[Camera]` | Resolution, exposure compensation, crop factors |
| `[GreenOnBrown]` | Colour thresholds (ExG, Hue, Saturation, Brightness min/max), minimum detection area |
| `[GreenOnGreen]` | YOLO model path, confidence, class filtering, actuation mode (for in-crop weed detection) |
| `[Controller]` | Hardware controller type (`none`, `ute`, `advanced`) and pin mappings |
| `[DataCollection]` | Image sampling settings, save directory, logging |
| `[Relays]` | Maps relay IDs to GPIO pin numbers |
| `[Tracking]` | ByteTrack weed tracking settings |
| `[Visualisation]` | Display settings when running with `--show-display` |
| `[Sensitivity]` | Active sensitivity preset |
| `[Sensitivity_Low/Medium/High]` | Built-in sensitivity preset thresholds |

---

## All configurable options

Defaults shown are from `GENERAL_CONFIG.ini`.

### `[System]`

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `algorithm` | `exhsv` | `exg`, `exhsv`, `hsv`, `lut`, `gog`, `gog-hybrid` | Detection algorithm (see table below) |
| `input_file_or_directory` | *(empty)* | File or directory path | Path to video, image, or directory for offline processing. Leave empty for live camera |
| `relay_num` | `4` | 0+ (integer) | Number of relays connected to the OWL. Must match entries in `[Relays]` |
| `actuation_duration` | `0.15` | Seconds (float) | How long each relay stays on when a weed is detected |
| `delay` | `0` | Seconds (float) | Delay between detection and relay actuation. Use for speed/distance compensation |
| `actuation_top` | `0.0` | 0.0 to 1.0 (float) | Top of the actuation band as a fraction of cropped height (0.0 = top). A weed fires its relay only while its centre is inside the band. Raise to ignore weeds too far ahead |
| `actuation_bottom` | `1.0` | 0.0 to 1.0 (float) | Bottom of the actuation band as a fraction of cropped height (1.0 = bottom). Lower to ignore weeds too close |
| `actuation_zone` | `100` | 1--100 (integer) | **Legacy** bottom-anchored zone (%). Used only if `actuation_top`/`actuation_bottom` are absent |

### Detection algorithms

| Algorithm | Name | Formula / Method | Notes |
|-----------|------|-----------------|-------|
| `exg` | Excess Green | 2g - r - b | Simple and fast. Woebbecke et al. 1995 |
| `exhsv` | ExG + HSV combined | Normalised ExG masked by HSV thresholds | **Default.** Best balance of accuracy and robustness |
| `hsv` | HSV thresholding | Hue/Saturation/Value range filter | Fast, but sensitive to lighting changes |
| `lut` | Painted look-up table | 32x32x32 BGR table baked from operator weed/background strokes | Set `lut_profile` and `lut_sensitivity` in `[GreenOnBrown]` |
| `gog` | Green-on-Green | Ultralytics YOLO object detection | For in-crop weed detection. Requires a trained model (see `[GreenOnGreen]`) |
| `gog-hybrid` | AI + Colour | YOLO crop mask + ExHSV colour detection | Uses YOLO to identify crop regions, then runs ExHSV on non-crop areas. Best of both worlds for in-crop scenarios |

All algorithms except `gog`, `gog-hybrid`, and `hsv` use the `[GreenOnBrown]` thresholds. The `hsv` algorithm uses only the HSV thresholds (hue, saturation, brightness). The `gog` algorithm ignores `[GreenOnBrown]` entirely and uses `[GreenOnGreen]` settings instead. The `gog-hybrid` algorithm uses both `[GreenOnGreen]` (for YOLO crop detection) and `[GreenOnBrown]` (for ExHSV weed detection in non-crop areas).

### `[Camera]`

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `resolution_width` | `1456` | 1+ (integer) | Camera capture width in pixels |
| `resolution_height` | `1088` | 1+ (integer) | Camera capture height in pixels |
| `exp_compensation` | `-2` | -10 to 10 (integer) | Exposure compensation. Negative = darker (reduces sky/soil glare) |
| `awb_mode` | `auto` | `auto`, `daylight`, `cloudy`, `tungsten`, `fluorescent`, `indoor`, `manual` | White balance. `auto` matches rpicam-hello. Presets pin the colour temperature to a narrow window of the Pi tuning file and render Arducam IMX296 modules red. `manual` disables auto white balance and applies the gains below; "Calibrate white balance" on the dashboard/app fills them in. Applied live (no restart) on picamera2 |
| `awb_red_gain` | `2.0` | 0.1 to 8.0 (float) | Red colour gain, used only when `awb_mode = manual`. Higher = redder |
| `awb_blue_gain` | `2.0` | 0.1 to 8.0 (float) | Blue colour gain, used only when `awb_mode = manual` |
| `rotation` | `auto` | `auto`, `0`, `180` | Image rotation. `auto` is upright for the Global Shutter camera (imx296, OWL 3.0 mount) and `180` for the classic enclosure (HQ/CM3 mount upside down), unless `GEOMETRY.ini` has `auto_rotation`. Restart to apply |
| `auto_rotation` | not set | `0`, `180` | `GEOMETRY.ini` only. What `rotation = auto` means on this OWL |
| `awb_red_correction`, `awb_blue_correction` | not set | 0.2 to 5.0 (float) | `GEOMETRY.ini` only. Multiply the gains auto white balance and the presets choose, to suit the lens. Not used when `awb_mode = manual` |
| `crop_left` | `0.02` | 0.0 to 0.49 (float) | Fraction of image width cropped from the left edge |
| `crop_right` | `0.02` | 0.0 to 0.49 (float) | Fraction of image width cropped from the right edge |
| `crop_top` | `0.02` | 0.0 to 0.49 (float) | Fraction of image height cropped from the top edge |
| `crop_bottom` | `0.02` | 0.0 to 0.49 (float) | Fraction of image height cropped from the bottom edge. Relay lanes spread across the cropped width and recenter automatically |
| `crop_factor_horizontal` | `0.02` | 0.0 to 0.5 (float) | **Legacy** symmetric horizontal crop. Used only if `crop_left`/`crop_right` are absent |
| `crop_factor_vertical` | `0.02` | 0.0 to 0.5 (float) | **Legacy** symmetric vertical crop. Used only if `crop_top`/`crop_bottom` are absent |

Higher resolution gives better detection of small weeds but is slower. The dashboard provides resolution presets as a dropdown.

> **Geometry lives in `GEOMETRY.ini`.** The crop edges (`crop_left/right/top/bottom`)
> and the actuation band (`actuation_top/bottom`) are per-unit mount geometry kept in
> a separate `config/GEOMETRY.ini`, read **last** so it always wins. Named detection
> configs never carry geometry, so switching/saving them doesn't disturb a unit's crop.
> Set it via the dashboard's **Adjust geometry** editor or by editing `GEOMETRY.ini`.

### `[GreenOnBrown]`

Used by all algorithms except `gog`. The ExG thresholds are used by `exg` and `exhsv`. The HSV thresholds are used by `hsv` and `exhsv`.

| Key | Default | Range | Description |
|-----|---------|-------|-------------|
| `exg_min` | `25` | 0--255 | Minimum Excess Green value. Pixels below this are ignored. Higher = stricter |
| `exg_max` | `200` | 0--255 | Maximum Excess Green value. Pixels above this are ignored |
| `hue_min` | `39` | 0--180 | Minimum hue (OpenCV scale). Green vegetation is roughly 35--85 |
| `hue_max` | `83` | 0--180 | Maximum hue |
| `saturation_min` | `50` | 0--255 | Minimum colour saturation. Low values include washed-out/grey pixels |
| `saturation_max` | `220` | 0--255 | Maximum colour saturation |
| `brightness_min` | `60` | 0--255 | Minimum brightness. Low values include very dark pixels (shadows) |
| `brightness_max` | `190` | 0--255 | Maximum brightness. High values include very bright pixels (glare) |
| `min_detection_area_percent` | `0.0075` | 0.0005--5 (float, % of frame) | Minimum weed size as a percentage of the detection frame area. Higher = ignore small detections. Resolution-independent |
| `invert_hue` | `False` | `True` / `False` | If True, detect pixels *outside* the hue range instead of inside. Useful for non-green targets |

> **Legacy:** older configs used `min_detection_area` (contour area in pixels). It is still accepted on read — OWL converts it to `min_detection_area_percent` at startup — but it is removed from files on the next save. New configs should use the percent key only.

**Tuning tips:** Start with the medium sensitivity preset and adjust using `--show-display` or the dashboard sliders. Wider ranges (lower mins, higher maxes) catch more weeds but increase false positives. Narrower ranges are more precise but may miss weeds in variable lighting.

### `[GreenOnGreen]`

Used when `algorithm = gog` or `algorithm = gog-hybrid`. Green-on-Green detection uses [Ultralytics YOLO](https://docs.ultralytics.com/) for object detection or instance segmentation. In `gog` mode, YOLO detects weeds directly. In `gog-hybrid` mode, YOLO identifies crop regions, which are masked out before running ExHSV colour detection on the remaining (non-crop) areas -- this combines AI crop recognition with colour-based weed detection for in-crop scenarios.

**Model format:** NCNN is the recommended format for Raspberry Pi -- it runs fastest on ARM CPUs. PyTorch (.pt) models also work but are slower. To convert a model to NCNN, use `yolo export model=your_model.pt format=ncnn`.

**Model loading:** Point `model_path` at an NCNN directory (containing `.param` and `.bin` files), a `.pt` file, or a parent directory containing models. OWL searches for NCNN models first, then falls back to `.pt` files.

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `model_path` | `models` | Directory or file path | Path to YOLO model. Can be an NCNN directory, `.pt` file, or parent directory containing models |
| `confidence` | `0.5` | 0.0--1.0 (float) | Minimum detection confidence. Lower = more detections (more false positives), higher = fewer but more certain |
| `detect_classes` | *(empty)* | Comma-separated class names | Filter detections to specific classes. Empty = detect all classes the model knows. A name the model does not have is ignored, with a warning. If the model has none of them, detection switches no outputs and the dashboard shows a fault |
| `map_classes` | *(empty)* | Comma-separated class names | Classes to record on the map. A class listed here and not in `detect_classes` is recorded but never switches an output. Empty = the same classes as `detect_classes`. To map a class without acting on it, `detect_classes` must name the classes to act on: left empty, it means every class. In `gog-hybrid`, `detect_classes` names the crop, and a class listed only here is kept out of the crop mask |
| `actuation_mode` | `centre` | `centre`, `zone` | How detections trigger relays (see below) |
| `min_detection_pixels` | `50` | 1+ (integer) | Minimum weed pixels in a relay lane to trigger actuation. Only used in `zone` mode |
| `inference_resolution` | `320` | 160--1280 (integer) | YOLO input resolution for `gog-hybrid` mode. Lower = faster inference, higher = better crop detection. Only used in hybrid mode |
| `crop_buffer_px` | `20` | 0--50 (integer) | Dilation buffer in pixels around detected crop regions in `gog-hybrid` mode. Larger buffer = more area masked as crop (fewer false positives on crop edges). Only used in hybrid mode |

**Actuation modes:**

- **`centre`** (default) -- Uses the centre point of each detection bounding box to determine which relay lane the weed falls in. Works with both detection and segmentation models. Simple and reliable.

- **`zone`** -- Uses the segmentation mask to count weed pixels in each relay lane. A relay fires only if the pixel count exceeds `min_detection_pixels`. **Requires a segmentation model** (detection-only models have no mask data). More precise for large or irregularly shaped weeds.

### `[Tracking]`

Optional weed tracking using ByteTrack. When enabled, YOLO runs in tracking mode to maintain consistent weed IDs across frames. This enables class smoothing (stabilising noisy per-frame class predictions) and crop mask stabilisation (persisting crop masks for a few frames after the crop leaves the field of view).

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `tracking_enabled` | `False` | `True` / `False` | Enable ByteTrack weed tracking |
| `track_class_window` | `5` | 1+ (integer) | Number of recent frames to use for majority-vote class smoothing |
| `track_crop_persist` | `3` | 0+ (integer) | Number of frames to persist a crop mask after the crop is no longer detected. Only used in `gog-hybrid` mode |

### `[Controller]`

Controls the optional hardware input controller (physical switches on the OWL unit). Most users set this to `none` and use the web dashboard instead.

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `controller_type` | `none` | `none`, `ute`, `advanced` | Hardware controller type. `none` = no physical switches |

**Shared LED pins** (used by both Ute and Advanced controllers):

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `status_led_pin` | `40` | 1--40 (BOARD pin) | Status indicator LED (boot, detection, recording states) |
| `gps_led_pin` | `38` | 1--40 (BOARD pin) | GPS status LED (solid = fix, flash = acquiring, double-flash = error) |

**Ute controller** (`controller_type = ute`) -- a single toggle switch:

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `switch_pin` | `36` | 1--40 (BOARD pin) | GPIO pin for the toggle switch |
| `switch_purpose` | `recording` | `recording`, `detection` | What the switch controls. `recording` toggles image saving, `detection` toggles weed detection |

**Advanced controller** (`controller_type = advanced`) -- multiple switches for full field control:

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `detection_mode_pin_up` | `36` | 1--40 (BOARD pin) | Switch pin for detection mode up |
| `detection_mode_pin_down` | `35` | 1--40 (BOARD pin) | Switch pin for detection mode down |
| `recording_pin` | `33` | 1--40 (BOARD pin) | Switch pin to toggle image recording |
| `sensitivity_pin` | `32` | 1--40 (BOARD pin) | Switch pin to cycle sensitivity presets (low/high toggle) |

> **Note:** All pin values use BOARD numbering (physical pin position on the header). Ute and Advanced controllers are mutually exclusive — only pins for the active controller type are used.

The hardware switch cycles between the Low and High sensitivity presets (two-position toggle). The web dashboard supports all three levels (low/medium/high) via MQTT. Both use the `SensitivityManager` which reads from the `[Sensitivity_*]` sections.

### `[Sensitivity]`

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `active` | `medium` | `low`, `medium`, `high`, or custom preset name | The currently active sensitivity preset |

### `[Sensitivity_Low]`, `[Sensitivity_Medium]`, `[Sensitivity_High]`

Each preset section contains the 8 threshold keys from `[GreenOnBrown]` plus `min_detection_area_percent`. When a preset is applied, these values overwrite the corresponding `[GreenOnBrown]` keys at runtime. (Legacy sections with `min_detection_area` in pixels still load — the value is converted to percent when applied.) Example:

```ini
[Sensitivity_Low]
exg_min = 25
exg_max = 200
hue_min = 41
hue_max = 80
saturation_min = 52
saturation_max = 218
brightness_min = 62
brightness_max = 188
min_detection_area_percent = 0.015
```

### `[Visualisation]`

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `image_loop_time` | `5` | Seconds (integer) | Time each image is displayed when processing a directory of images with `--show-display` |

### `[DataCollection]`

| Key | Default | Range / Valid values | Description |
|-----|---------|---------------------|-------------|
| `image_sample_enable` | `False` | `True` / `False` | Enable automatic image saving for dataset collection |
| `sample_method` | `whole` | `bbox`, `square`, `whole` | How images are saved. `whole` = full frame, `bbox` = cropped to detection bounding box, `square` = square crop around detection |
| `sample_frequency` | `30` | 1+ (integer) | Save an image every N frames. 30 = roughly once per second at 30fps |
| `save_directory` | `/media/owl/SanDisk` | Directory path | Where to save collected images. Typically a USB drive |
| `detection_enable` | `True` | `True` / `False` | Enable weed detection and relay actuation. Set to `False` for data-collection-only mode |
| `log_fps` | `False` | `True` / `False` | Log frames-per-second to the console |
| `camera_name` | `cam1` | Text string | Identifier for this camera in saved data. Useful for multi-camera rigs |

### `[Relays]`

Maps relay IDs to GPIO board pin numbers. The number of entries here must be at least `relay_num` from `[System]`.

| Key | Default | Range | Description |
|-----|---------|-------|-------------|
| `0` | `13` | 1--40 (board pin) | GPIO pin for relay 0 (leftmost spray zone) |
| `1` | `15` | 1--40 (board pin) | GPIO pin for relay 1 |
| `2` | `16` | 1--40 (board pin) | GPIO pin for relay 2 |
| `3` | `18` | 1--40 (board pin) | GPIO pin for relay 3 (rightmost spray zone) |

Add more entries (e.g. `4 = 22`) if you have more than 4 relays, and update `relay_num` to match.

---

## Infrastructure Config (CONTROLLER.ini)

`CONTROLLER.ini` controls how OWL connects to dashboards, networks, and GPS. It is **not included in the repository** -- it gets created automatically when you run the setup script (`owl_setup.sh`).

If `CONTROLLER.ini` does not exist, OWL runs in basic detection-only mode with no MQTT, no web dashboard, and no remote control. This is the default for a fresh install.

See `CONTROLLER_TEMPLATE.ini` for a fully documented reference with explanations of every setting. To create one manually:

```bash
cp config/CONTROLLER_TEMPLATE.ini config/CONTROLLER.ini
# Then edit CONTROLLER.ini with your settings
```

### Key sections in CONTROLLER.ini

| Section | What it controls |
|---------|-----------------|
| `[MQTT]` | Enable/disable MQTT, broker address, device ID |
| `[Network]` | Operation mode (`standalone` or `networked`), IP addresses. On the central controller, optional `subnet_prefix` (default `24`) tells the fleet roster the rig subnet size for phone-app OWL provisioning |
| `[WebDashboard]` | Flask dashboard port |
| `[GPS]` | GPS source, serial settings, networked GPS server config |
| `[Actuation]` | Speed-adaptive actuation settings |
| `[Cloud]` | Noktura cloud bridge (`enable`, `broker_host`, `broker_port`, `device_id`, `username`, `ca_cert`, `password_file`, `portal_url`) |

The `[Cloud]` section is managed by `owl_cloud_provision.sh` (run it with the credentials issued when the device is registered on the Noktura platform). It configures a mosquitto bridge from the local broker to the cloud broker; the bridge config at `/etc/mosquitto/conf.d/owl-cloud.conf` must stay in sync with this section, so prefer re-running the script over hand-editing. The bridge password lives in `password_file` (mode 600), never in `CONTROLLER.ini`.

---

## Mount geometry (GEOMETRY.ini)

`config/GEOMETRY.ini` holds the **per-unit** crop rectangle and actuation band — geometry that is physical to how *this* OWL is mounted. It is **device-resident and git-ignored**, and is created only when you first use the dashboard's "Adjust geometry" editor (or by copying the template by hand). While it is absent, OWL falls back to the legacy `crop_factor_*` / `actuation_zone` values in the active config, so a software update never overrides a unit's existing geometry.

See `config/GEOMETRY_TEMPLATE.ini` for a documented reference. To create one manually:

```bash
cp config/GEOMETRY_TEMPLATE.ini config/GEOMETRY.ini
# Then edit the crop_*/actuation_* fractions, or use the dashboard editor
```

Loading or saving a named detection config never touches geometry, and saving a detection config never captures it.

## How the two files work together

OWL reads both files on startup. `GENERAL_CONFIG.ini` is read first, then `CONTROLLER.ini` is layered on top. If the same key exists in both files, `CONTROLLER.ini` wins (this is how Python's ConfigParser merge works). This means old custom configs that still have `[MQTT]` or `[Network]` sections will still work -- `CONTROLLER.ini` values take precedence.

## Operation Modes

OWL supports three ways of running, depending on your setup:

### No controller (default)

Out of the box, with no setup script run and no `CONTROLLER.ini`, OWL just does detection. No dashboard, no MQTT, no remote control. It reads images from the camera, runs the detection algorithm, and triggers relays. This is the simplest setup -- just wire it up, power it on, and it works.

**When to use:** Single OWL unit where you just need it to spray weeds. No touchscreen, no remote monitoring needed. Configure detection thresholds using `--show-display` on a monitor, save to a preset file, and let it run.

### Standalone mode

A single OWL with its own WiFi hotspot and web dashboard. The OWL creates a WiFi network you can connect to from a phone, tablet, or in-cab touchscreen. The dashboard lets you start/stop detection, adjust thresholds with live camera preview, save presets, and monitor system health -- all from a browser.

Everything runs on one Pi: the detection loop, the MQTT broker, the web server, and the dashboard.

**When to use:** Single OWL unit where you want a touchscreen or remote control. Typical setup: OWL Pi with a 7" touchscreen mounted in the cab, connected to the OWL's own hotspot.

**Setup:** Run `owl_setup.sh`, select "yes" to dashboard, then select "Standalone" mode. The setup script creates the hotspot, installs the MQTT broker, configures Nginx, and writes `CONTROLLER.ini` with `mode = standalone`.

### Networked mode

Multiple OWLs connected to a shared WiFi network, all reporting to a central controller. The central controller runs on a separate Pi (typically in the cab with a touchscreen) and shows all connected OWLs in one dashboard. You can monitor, control, and configure every OWL from a single screen.

Each OWL connects to the network as a client with a static IP and publishes its state to the central MQTT broker. The central controller discovers OWLs automatically -- no manual registration needed.

**When to use:** Multi-boom or multi-unit setups. For example, a 36m spray rig with 3 OWLs each covering 12m, all visible and controllable from one in-cab display.

**Setup requires two scripts:**

1. **On the central controller Pi:** Run `controller/networked/in-cab_controller_setup.sh`. This installs the MQTT broker, the networked dashboard, configures WiFi, and optionally sets up kiosk mode for a touchscreen.

2. **On each OWL Pi:** Run `owl_setup.sh`, select "yes" to dashboard, then select "Networked" mode. Enter the central controller's IP when prompted. The setup script configures WiFi as a client, writes `CONTROLLER.ini` with `mode = networked` and the broker IP pointing to the controller.

## GPS Setup

OWL supports GPS tracking via a Teltonika RUTX14 (or similar) industrial router that pushes NMEA sentences over TCP. GPS data is used for:

- Live speed, heading, and satellite display on the GPS tab
- Session statistics: distance travelled, time active, area covered (hectares)
- GeoJSON track recording saved to disk for each detection session

### How it works

The **central controller** (networked mode) runs a TCP server that listens for NMEA connections. The Teltonika router connects to this server and pushes standard NMEA sentences (`$GPRMC`, `$GPGGA`, `$GPVTG`, `$GPGSV`). The GPS Manager parses these, updates the live GPS state, and feeds the session tracker and track recorder.

```
Teltonika RUTX14          Central Controller (Pi)           Browser
    GPS antenna               GPSManager                    GPS Tab
        |                         |                            |
        +--- NMEA over TCP ------>| port 8500                  |
                                  |  parse NMEA                |
                                  |  update GPSState           |
                                  |  update SessionStats       |
                                  |  write GeoJSON track       |
                                  |                            |
                                  +--- /api/gps (JSON) ------->|
                                                               | speed, heading
                                                               | satellites, area
```

Sessions auto-start when any OWL begins detection and auto-stop when all OWLs stop.

### Step 1: Configure CONTROLLER.ini on the central controller

Edit `config/CONTROLLER.ini` on the Pi running the networked controller:

```ini
[GPS]
# Enable the GPS TCP server
enable = True

# TCP port to listen on (must match Teltonika config)
nmea_port = 8500

# Spray boom width in metres (for area calculation)
boom_width = 12.0

# Directory for GeoJSON track files
track_save_directory = tracks
```

The `source`, `port`, and `baudrate` keys are only used by owl.py for serial GPS modules -- they are ignored by the networked controller.

### Step 2: Configure the Teltonika RUTX14

On the Teltonika router's web interface (typically `192.168.1.1`):

1. **Services > GPS > General**: Enable GPS
2. **Services > GPS > NMEA Forwarding**:
   - Enable NMEA forwarding
   - Protocol: **TCP**
   - Hostname/IP: the central controller's IP address (e.g. `192.168.1.2`)
   - Port: **8500** (must match `nmea_port` in CONTROLLER.ini)
   - NMEA sentences: enable at minimum **GGA** and **RMC**. Also enable **VTG** (speed) and **GSV** (satellites) for full data.

### Step 3: Firewall

The setup script (`controller/shared/setup.sh`) automatically opens port 8500 in UFW:

```bash
sudo ufw allow 8500/tcp
```

If you didn't use the setup script, add this rule manually.

### Step 4: Verify

1. Restart the networked controller: `sudo systemctl restart owl-controller.service` (or run `python controller/networked/networked.py` manually)
2. Check the logs for: `GPS Manager started on port 8500` and `GPS client connected from ...`
3. Open the GPS tab in the browser -- it should show satellite count, speed, and heading once the Teltonika gets a GPS fix

### Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| GPS tab shows "DISCONNECTED" | GPSManager not started | Check `enable = True` in `[GPS]` section of CONTROLLER.ini |
| GPSManager started but no client connects | Teltonika can't reach the controller | Verify network connectivity: `ping <controller-ip>` from Teltonika. Check UFW: `sudo ufw status` should show 8500/tcp ALLOW |
| Client connects but no fix data | Teltonika GPS has no satellite lock | Check the Teltonika GPS status page. Move to a location with sky visibility. First fix can take several minutes |
| Speed shows 0 but position is valid | VTG sentence not enabled on Teltonika | Enable VTG in Teltonika NMEA forwarding settings |
| Track files are empty | Session never started | Detection must be enabled on at least one OWL. Sessions auto-start/stop with detection |

### GPS config reference

| Key | Used by | Default | Description |
|-----|---------|---------|-------------|
| `source` | owl.py | `none` | GPS source for individual OWL (`none`/`serial`/`tcp`) |
| `port` | owl.py | `/dev/ttyUSB0` | Serial port (when `source = serial`) |
| `baudrate` | owl.py | `9600` | Serial baud rate (when `source = serial`) |
| `enable` | networked controller | `False` | Start GPS TCP server on the central controller |
| `nmea_port` | networked controller | `8500` | TCP port for NMEA connections |
| `boom_width` | networked controller | `12.0` | Boom width in metres for area calculation |
| `track_save_directory` | networked controller | `tracks` | Directory for GeoJSON track files |

## Custom presets saved from the dashboard

When you save a new preset from the dashboard (standalone or networked), it creates a timestamped INI file in this directory (e.g. `config_20260207_153022.ini`) and saves the preset as a new `[Sensitivity_*]` section. You can set any saved preset as the active boot config from the dashboard.
