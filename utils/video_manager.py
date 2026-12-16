from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse

import cv2
import numpy as np
import time
import platform
import subprocess

from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Optional
from threading import Thread, Event, Condition, Lock
from utils.log_manager import LogManager
from utils.error_manager import CameraNotFoundError

# determine availability of picamera versions
try:
    from picamera.array import PiRGBArray
    from picamera import PiCamera
    PICAMERA_VERSION = 'legacy'

except Exception as e:
    PICAMERA_VERSION = None

try:
    from picamera2 import Picamera2
    from libcamera import Transform
    import libcamera
    PICAMERA_VERSION = 'picamera2'

except Exception as e:
    PICAMERA_VERSION = None
    libcamera = None


def is_raspberry_pi() -> bool:
    """Check if running on a Raspberry Pi."""
    try:
        with open('/proc/device-tree/model', 'r') as f:
            model = f.read().lower()
            return 'raspberry pi' in model
    except (FileNotFoundError, IOError):
        return False


def get_platform_info() -> dict:
    """Get platform information for camera selection."""
    return {
        'system': platform.system(),
        'is_rpi': is_raspberry_pi(),
        'picamera_version': PICAMERA_VERSION
    }


# Preset names -> libcamera AwbModeEnum attribute names
AWB_PRESET_ENUMS = {
    'auto': 'Auto',
    'daylight': 'Daylight',
    'cloudy': 'Cloudy',
    'tungsten': 'Tungsten',
    'fluorescent': 'Fluorescent',
    'indoor': 'Indoor',
}


def measure_white_card(frame):
    """Is the middle of a BGR frame one plain, well-lit surface, and how far
    is it from grey?

    Returns (red, blue): green divided by red and green divided by blue over
    the middle third, each 1.0 when the surface shows as neutral. Returns
    None when the middle is a scene and not a plain surface, when a card does
    not fill it, or when it is too dark or too bright to measure.

    Used by the white-balance calibration: a white or grey card is measured
    directly, so the result does not depend on the sensor tuning file.
    """
    if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] < 3:
        return None
    height, width = frame.shape[:2]
    if height < 48 or width < 48:
        return None
    middle = frame[height // 3: 2 * height // 3, width // 3: 2 * width // 3, :3]
    small = cv2.resize(middle, (64, 64), interpolation=cv2.INTER_AREA).astype(np.float32)
    blocks = cv2.resize(small, (8, 8), interpolation=cv2.INTER_AREA)
    # Too dark to measure, or green itself blown out. A red or blue channel
    # at its limit is allowed: under a strong cast it starts there, and the
    # calibration brings it down as it corrects.
    if float(blocks.min()) < 20 or float(blocks[:, :, 1].max()) > 250:
        return None
    # Plain: nothing is left once each block's own level is taken out
    detail = small - cv2.resize(blocks, (64, 64), interpolation=cv2.INTER_NEAREST)
    if float(np.abs(detail).mean()) > 0.03 * float(small.mean()):
        return None
    # One colour: the blocks agree on how red and how blue they are
    total = blocks.sum(axis=2)
    if float((blocks[:, :, 2] / total).std()) > 0.015 or float((blocks[:, :, 0] / total).std()) > 0.015:
        return None
    blue, green, red = (float(blocks[:, :, channel].mean()) for channel in range(3))
    return green / red, green / blue


def build_awb_controls(awb_mode='auto', awb_red_gain=2.0, awb_blue_gain=2.0,
                       exp_compensation=None) -> dict:
    """Translate [Camera] white-balance config into libcamera controls.

    Single source of truth used at stream init and by live updates.
    AwbEnable is sent explicitly every time so switching back from manual
    re-enables auto white balance. Returns {} when libcamera is unavailable.

    Default is auto (what rpicam-hello uses). The presets restrict the Pi
    AWB search to a narrow colour-temperature window of the sensor tuning
    file (daylight = 5500-6500 K on imx296.json), which renders modules
    whose lens/IR filter sit off the Pi GS calibration curve (Arducam
    IMX296) strongly red.
    """
    if libcamera is None:
        return {}

    mode = str(awb_mode).strip().lower()
    controls = {}
    if mode == 'manual':
        controls['AwbEnable'] = False
        controls['ColourGains'] = (float(awb_red_gain), float(awb_blue_gain))
    else:
        if mode not in AWB_PRESET_ENUMS:
            LogManager.get_logger(__name__).warning(
                f"Unknown awb_mode '{awb_mode}', falling back to auto")
            mode = 'auto'
        controls['AwbEnable'] = True
        controls['AwbMode'] = getattr(libcamera.controls.AwbModeEnum,
                                      AWB_PRESET_ENUMS[mode])
    if exp_compensation is not None:
        controls['ExposureValue'] = int(exp_compensation)
    return controls


class StreamingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed_path = urlparse(self.path)
        main_path = parsed_path.path

        owl = self.server.owl_instance

        if main_path == '/stream.mjpg':
            self.send_response(200)
            self.send_header('Age', 0)
            self.send_header('Cache-Control', 'no-cache, private')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Content-Type', 'multipart/x-mixed-replace; boundary=FRAME')
            self.end_headers()
            try:
                while True:
                    frame = owl.get_latest_stream_frame()
                    if frame is not None:
                        ret, buffer = cv2.imencode('.jpg', frame,
                                                   [cv2.IMWRITE_JPEG_QUALITY, 70])
                        if not ret:
                            continue
                        self.wfile.write(b'--FRAME\r\n')
                        self.send_header('Content-Type', 'image/jpeg')
                        self.send_header('Content-Length', len(buffer))
                        self.end_headers()
                        self.wfile.write(buffer)
                        self.wfile.write(b'\r\n')

                    time.sleep(1 / 30)  # Aim for ~30 FPS

            except BrokenPipeError:
                owl.logger.info(f"Streaming client disconnected (expected): {self.client_address}")

            except Exception as e:
                owl.logger.warning(f'Removed streaming client {self.client_address}: {e}')

        elif main_path == '/latest_frame.jpg':
            try:
                frame = owl.get_latest_stream_frame()
                if frame is not None:
                    ret, buffer = cv2.imencode('.jpg', frame,
                                               [cv2.IMWRITE_JPEG_QUALITY, 95])  # Higher quality for download
                    if ret:
                        self.send_response(200)
                        self.send_header('Content-Type', 'image/jpeg')
                        self.send_header('Content-Length', len(buffer))
                        self.end_headers()
                        self.wfile.write(buffer)
                        return

                self.send_error(404, 'No frame available')
            except Exception as e:
                owl.logger.error(f"Could not serve latest_frame.jpg: {e}")
                self.send_error(500)

        else:
            self.send_error(404)
            self.end_headers()

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    """Handle requests in a separate thread and hold a reference to the Owl instance."""

    # MJPEG client threads sit in a while-True send loop; as non-daemon
    # threads they block interpreter exit until systemd SIGKILLs the
    # process, which slows every service restart.
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, owl_instance):
        self.owl_instance = owl_instance
        super().__init__(server_address, RequestHandlerClass)

# class to support webcams
class WebcamStream:
    def __init__(self, src=0, resolution=(640, 480), framerate=30):
        self.logger = LogManager.get_logger(__name__)
        self.name = "WebcamStream"
        self.logger.info(f'Camera type: {self.name}')

        self.stream = cv2.VideoCapture(src)

        # Check if the stream opened successfully
        if not self.stream.isOpened():
            self.stream.release()
            self.logger.error(f'Unable to open video source: {src}')
            raise ValueError(f'Unable to open video source: {src}')

        target_width, target_height = resolution

        self.stream.set(cv2.CAP_PROP_FRAME_WIDTH, target_width)
        self.stream.set(cv2.CAP_PROP_FRAME_HEIGHT, target_height)
        self.stream.set(cv2.CAP_PROP_FPS, framerate)

        self.frame_width = int(self.stream.get(cv2.CAP_PROP_FRAME_WIDTH))
        self.frame_height = int(self.stream.get(cv2.CAP_PROP_FRAME_HEIGHT))
        actual_fps = self.stream.get(cv2.CAP_PROP_FPS)

        if (self.frame_width, self.frame_height) != (target_width, target_height):
            self.logger.warning(
                f"Requested resolution {target_width}x{target_height}, "
                f"but got {self.frame_width}x{self.frame_height} from webcam."
            )

        if actual_fps != 0 and abs(actual_fps - framerate) > 1:
            self.logger.warning(
                f"Requested FPS {framerate}, but webcam reports {actual_fps:.1f}."
            )

        # read the first frame from the stream
        self.grabbed, self.frame = self.stream.read()
        if not self.grabbed:
            self.stream.release()
            self.logger.error(f'Unable to read from video source: {src}')
            raise ValueError(f'Unable to read from video source: {src}')

        # Each frame is handed out once (as PiCamera2Stream), so a webcam that
        # stops delivering is seen as stopped instead of the last frame being
        # processed again forever. last_frame_at (monotonic) is stamped on
        # arrival for owl.py's camera watchdog.
        self.condition = Condition()
        self.frame_available = True
        self.last_frame_at = time.monotonic()

        # initialize the thread name, stop event, and the thread itself
        self.stop_event = Event()
        self.thread = Thread(target=self.update, name=self.name, args=())
        self.thread.daemon = True

    def start(self):
        self.thread.start()
        return self

    def update(self):
        # keep looping infinitely until the thread is stopped
        try:
            while not self.stop_event.is_set():
                # Read the next frame from the stream
                grabbed, frame = self.stream.read()

                # If not grabbed, end of the stream has been reached.
                if not grabbed:
                    self.grabbed = False
                    self.stop_event.set()  # Ensure the loop stops if no frame is grabbed
                    break
                with self.condition:
                    self.grabbed, self.frame = grabbed, frame
                    self.frame_available = True
                    self.last_frame_at = time.monotonic()
                    self.condition.notify_all()
        except Exception as e:
            self.logger.error(f"Exception in WebcamStream update loop: {e}", exc_info=True)
        finally:
            # Clean up resources after loop is done
            self.stream.release()
            with self.condition:
                self.condition.notify_all()

    def read(self):
        frame, _ = self.read_with_metadata()
        return frame

    def read_with_metadata(self, timeout=1.0):
        """The next new frame, or (None, None) after timeout seconds or once
        the stream has ended. Webcams expose no per-frame capture metadata."""
        deadline = time.monotonic() + timeout
        with self.condition:
            while not self.frame_available:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self.stop_event.is_set():
                    return None, None
                self.condition.wait(timeout=remaining)
            self.frame_available = False
            return self.frame, None

    def stop(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2.0)
        if self.stream.isOpened():
            self.stream.release()


# How long PiCamera2Stream waits for a frame before it restarts the stream
FRAME_WAIT_S = 1.0


class PiCamera2Stream:
    def __init__(self, src=0, resolution=(416, 320), exp_compensation=-2,
                 awb_mode='auto', awb_red_gain=2.0, awb_blue_gain=2.0,
                 rotation='auto', awb_correction=(1.0, 1.0), **kwargs):
        self.logger = LogManager.get_logger(__name__)
        self.name = 'Picamera2Stream'
        self.logger.info(f'Camera type: {self.name}')
        self.size = resolution  # picamera2 uses size instead of resolution, keeping this consistent
        self.frame_width = None
        self.frame_height = None
        self.frame = None
        self.frame_metadata = None
        self.frame_available = False
        self.last_frame_at = None
        self._stream_lost = False

        self.stopped = Event()
        self.condition = Condition()
        self.lock = Lock()

        # set the picamera2 config and controls. Refer to picamera2 documentation for full explanations:

        self.configurations = {
            # for those checking closely, using RGB888 may seem incorrect, however libcamera means a BGR format. Check
            # https://github.com/raspberrypi/picamera2/issues/848 for full explanation.
            "format": 'RGB888',
            "size": self.size
        }

        # Current WB/exposure state, merged by set_camera_controls so partial
        # live updates (e.g. red gain only) keep the other current values.
        self._awb_state = {
            'awb_mode': awb_mode,
            'awb_red_gain': awb_red_gain,
            'awb_blue_gain': awb_blue_gain,
            'exp_compensation': exp_compensation,
        }

        self.controls = {"AeExposureMode": 1}
        self.controls.update(build_awb_controls(**self._awb_state))
        # Or if you prefer split logs for different aspects:
        self.logger.info("Setting camera format", extra=dict(
            format='RGB888',
            image_size=list(self.size),
            note='RGB888 represents BGR format in libcamera'))

        self.logger.info("Setting camera controls", extra=dict(
            exposure_mode=1,
            awb_mode=awb_mode,
            awb_red_gain=awb_red_gain,
            awb_blue_gain=awb_blue_gain,
            exposure_value=exp_compensation))

        # Update config with any additional/overridden parameters
        self.controls.update(kwargs)

        # Initialize the camera
        self.camera = self._open_camera(src, *awb_correction)
        self.camera_model = self.camera.camera_properties['Model']

        if self.camera_model == 'imx296':
            self.logger.info('[INFO] Using IMX296 Global Shutter Camera')

        elif self.camera_model == 'imx477':
            self.logger.info('[INFO] Using IMX477 HQ Camera')

        elif self.camera_model == 'imx708':
            self.logger.info('[INFO] Using Raspberry Pi Camera Module 3. Setting focal point at 1.2 m...')
            self.controls['AfMode'] = libcamera.controls.AfModeEnum.Manual
            self.controls['LensPosition'] = 1.2

        else:
            self.logger.info('[INFO] Unrecognised camera module, continuing with default settings.')

        self.rotation = self._resolve_rotation(rotation, self.camera_model)
        flip = (self.rotation == 180)

        try:
            self.config = self.camera.create_preview_configuration(main=self.configurations,
                                                                   transform=Transform(hflip=flip, vflip=flip),
                                                                   queue=False,
                                                                   controls=self.controls)
            self.camera.configure(self.config)
            self.camera.start()

            # set dimensions directly from the video feed
            self.frame_width = self.camera.camera_configuration()['main']['size'][0]
            self.frame_height = self.camera.camera_configuration()['main']['size'][1]

            # allow the camera time to warm up
            time.sleep(2)

        except Exception as e:
            self.logger.error(f"Failed to initialize PiCamera2: {e}", exc_info=True)
            raise

        if self.frame_width != resolution[0] or self.frame_height != resolution[1]:
            message = (f"The actual frame size ({self.frame_width}x{self.frame_height}) "
                       f"differs from the expected resolution ({resolution[0]}x{resolution[1]}).")
            self.logger.warning(message)

    def _open_camera(self, src, red, blue):
        """Open the camera, with auto white balance corrected for its lens.

        red and blue multiply the gains auto (and the presets) choose; locked
        gains are used as they are. The tuning file is named after the sensor,
        so the camera is opened once to ask. Not Picamera2.global_camera_info():
        after that call libcamera ignores the tuning. Without the correction
        the OWL still runs, with the standard colours."""
        camera = Picamera2(src)
        if (red, blue) == (1.0, 1.0):
            return camera
        try:
            tuning = Picamera2.load_tuning_file(f"{camera.camera_properties['Model']}.json")
            awb = Picamera2.find_tuning_algo(tuning, 'rpi.awb')
            awb['sensitivity_r'], awb['sensitivity_b'] = red, blue
        except Exception as e:
            self.logger.error(f'White balance correction not applied: {e!r}')
            return camera
        camera.close()
        self.logger.info(f'[INFO] Auto white balance corrected: red x{red:g}, blue x{blue:g}')
        return Picamera2(src, tuning=tuning)

    def _resolve_rotation(self, rotation, camera_model):
        """Sensor mounting differs between OWL builds: the classic enclosure
        mounts the HQ (imx477) / CM3 (imx708) modules upside down — the
        long-standing hardcoded 180 — while GS (imx296) OWL 3.0 units mount
        upright. 'auto' picks by sensor; an explicit [Camera] rotation of
        0 or 180 always wins."""
        value = str(rotation).strip().lower()
        if value in ('0', '180'):
            resolved = int(value)
            self.logger.info(f'[INFO] Camera rotation: {resolved} deg (from config)')
            return resolved
        if value != 'auto':
            self.logger.warning(
                f"Invalid rotation '{rotation}' (use auto, 0 or 180) - using auto")
        resolved = 0 if camera_model == 'imx296' else 180
        self.logger.info(
            f'[INFO] Camera rotation: {resolved} deg (auto for {camera_model})')
        return resolved

    def start(self):
        # Start the thread to update frames
        self.thread = Thread(target=self.update, name=self.name, args=())
        self.thread.daemon = True
        self.thread.start()
        return self

    def _cancel_waiting_capture(self):
        """picamera2 runs a stop only after the capture call that is waiting
        for a frame, and that call never returns once frames have stopped.
        Older picamera2 has no such call to cancel with."""
        cancel = getattr(self.camera, 'cancel_all_and_flush', None)
        if cancel:
            cancel()

    def _restart_stream(self):
        """No frame for FRAME_WAIT_S: stop and start the stream in place. A
        sensor that reset itself sits in standby until the stream is started
        again. Controls set on the running camera are kept."""
        if not self._stream_lost:
            self._stream_lost = True
            self.logger.warning(f'No frame from the camera for {FRAME_WAIT_S:g} s: restarting the stream')
        try:
            self._cancel_waiting_capture()
            self.camera.stop()
            self.camera.start()
        except Exception as e:
            # Sensor not answering (cable out): the next pass tries again
            self.logger.debug(f'Camera stream restart failed: {e}')
            self.stopped.wait(FRAME_WAIT_S)

    def update(self):
        try:
            while not self.stopped.is_set():
                try:
                    # capture_request gives the frame AND its per-frame metadata
                    # (ExposureTime, AnalogueGain, Lux, ...) atomically for EXIF.
                    request = self.camera.capture_request(wait=FRAME_WAIT_S)
                    try:
                        frame = request.make_array("main")  # copies, safe after release
                        metadata = request.get_metadata()
                    finally:
                        request.release()  # mandatory — buffer pool exhausts otherwise

                except (TimeoutError, FutureTimeoutError):
                    self._restart_stream()
                    continue

                except Exception as e:
                    try:
                        dmesg_raw = subprocess.check_output(['dmesg', '-T'], text=True, stderr=subprocess.DEVNULL)
                        dmesg_tail = "\n".join(dmesg_raw.splitlines()[-50:])
                    except Exception:
                        dmesg_tail = "Could not read dmesg output."

                    original = f"Exception during Picamera2.capture_request(): {e}\n\nRecent kernel/libcamera messages (tail 50 lines):\n{dmesg_tail}"
                    err = CameraNotFoundError(error_type="capture_exception", original_error=original)

                    self.logger.critical(str(err), exc_info=True, extra={'error_code': 'camera_capture_exception'})
                    raise err

                if frame is None:
                    try:
                        dmesg_raw = subprocess.check_output(['dmesg', '-T'], text=True, stderr=subprocess.DEVNULL)
                        dmesg_tail = "\n".join(dmesg_raw.splitlines()[-50:])
                    except Exception:
                        dmesg_tail = "Could not read dmesg output."

                    original = (
                            "capture_request returned None (no frame). This commonly indicates a camera I/O error.\n\n"
                            "Recent kernel/libcamera messages (tail 50 lines):\n" + dmesg_tail
                    )
                    err = CameraNotFoundError(error_type="no_frame", original_error=original)
                    self.logger.critical(str(err), extra={'error_code': 'camera_no_frame'})

                    raise err

                if self._stream_lost:
                    self._stream_lost = False
                    self.logger.info('Camera stream is back')

                with self.lock:
                    self.frame = frame
                    self.frame_metadata = metadata
                    self.frame_available = True
                    # Stamped on arrival (capture thread), so owl.py's camera
                    # watchdog measures the camera, not a slow detector
                    self.last_frame_at = time.monotonic()

                with self.condition:
                    self.condition.notify_all()

        except CameraNotFoundError:
            raise

        except Exception as e:
            self.logger.error(f"Exception in PiCamera2Stream update loop: {e}", exc_info=True)

        finally:
            try:
                self.camera.stop()
            except Exception:
                self.logger.debug("Camera stop raised an exception during cleanup.", exc_info=True)

    def read(self):
        # return the frame most recently read
        frame, _ = self.read_with_metadata()
        return frame

    def read_with_metadata(self, timeout=1.0):
        # return the most recent frame and its capture metadata atomically.
        # (None, None) once the capture thread has died (camera unplugged, I/O
        # error) or after timeout seconds with no new frame: a capture thread
        # stuck inside capture_request is alive but delivers nothing, and the
        # loop used to wait on it forever with the nozzles as they were.
        deadline = time.monotonic() + timeout
        with self.condition:
            while not self.frame_available:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self.thread.is_alive():
                    return None, None
                self.condition.wait(timeout=min(remaining, 1.0))

            with self.lock:
                self.frame_available = False
                return self.frame, self.frame_metadata

    def set_camera_controls(self, params: dict) -> bool:
        """Live-apply any subset of {awb_mode, awb_red_gain, awb_blue_gain,
        exp_compensation} against the running camera.

        Partial updates merge into the stream-held current state so e.g. a
        red-gain-only change keeps the current mode. picamera2 queues
        set_controls internally, so calling from the MQTT thread needs no lock.
        """
        for key in ('awb_mode', 'awb_red_gain', 'awb_blue_gain', 'exp_compensation'):
            if key in params:
                self._awb_state[key] = params[key]
        controls = build_awb_controls(**self._awb_state)
        if not controls:
            return False
        self.camera.set_controls(controls)
        self.logger.info("Live camera controls applied", extra=dict(**self._awb_state))
        return True

    def set_exposure_override(self, exposure_us=None, gain=None) -> bool:
        """Hold the shutter and/or gain (utils/exposure_governor.py), or hand
        them back to auto exposure with None.

        libcamera on Trixie has ExposureTimeMode/AnalogueGainMode; older
        builds treat a non-zero ExposureTime/AnalogueGain as manual and 0 as
        auto. Fixing only the shutter leaves the AGC free to raise the gain,
        which is the point. Confirm on each sensor with tools/shutter_cap_probe.py.
        """
        available = self.camera.camera_controls
        controls = {}
        if 'ExposureTimeMode' in available:
            modes = libcamera.controls.ExposureTimeModeEnum
            controls['ExposureTimeMode'] = modes.Manual if exposure_us else modes.Auto
            if exposure_us:
                controls['ExposureTime'] = int(exposure_us)
        else:
            controls['ExposureTime'] = int(exposure_us or 0)
        if 'AnalogueGainMode' in available:
            modes = libcamera.controls.AnalogueGainModeEnum
            controls['AnalogueGainMode'] = modes.Manual if gain else modes.Auto
            if gain:
                controls['AnalogueGain'] = float(gain)
        else:
            controls['AnalogueGain'] = float(gain or 0)
        try:
            self.camera.set_controls(controls)
        except Exception as e:
            self.logger.warning(f"Exposure override not applied: {e}")
            return False
        self.logger.info("Exposure override", extra=dict(exposure_us=exposure_us, gain=gain))
        return True

    def restarts_itself(self):
        """True while the capture thread is alive: it restarts a lost stream
        itself, so the OWL need not open the camera again."""
        return self.thread.is_alive()

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=2)
        try:
            self._cancel_waiting_capture()
            self.camera.stop()
        except Exception as e:
            self.logger.warning(f"Camera stop failed: {e}")
        # close() releases the device: without it a new Picamera2(0) in the
        # same process (owl.py re-opening a lost camera) fails as busy
        try:
            self.camera.close()
        except Exception as e:
            self.logger.warning(f"Camera close failed: {e}")
        time.sleep(2)  # Allow time for the camera to be released properly


# Preset names -> legacy picamera awb_mode strings (differ from libcamera)
LEGACY_AWB_MODES = {
    'auto': 'auto',
    'daylight': 'sunlight',
    'cloudy': 'cloudy',
    'tungsten': 'tungsten',
    'fluorescent': 'fluorescent',
    'indoor': 'incandescent',
}


class PiCameraStream:
    def __init__(self, resolution=(416, 320), exp_compensation=-2,
                 awb_mode='auto', awb_red_gain=2.0, awb_blue_gain=2.0,
                 rotation='auto', awb_correction=None, **kwargs):
        # awb_correction: not possible on this older camera library
        self.logger = LogManager.get_logger(__name__)
        self.name = 'PicameraStream'
        self.logger.info(f'Camera type: {self.name}')
        self.frame_width = None
        self.frame_height = None

        awb_mode = str(awb_mode).strip().lower()
        try:
            self.camera = PiCamera()

            self.camera.resolution = resolution
            self.camera.exposure_mode = 'beach'
            if awb_mode == 'manual':
                self.camera.awb_mode = 'off'
                self.camera.awb_gains = (float(awb_red_gain), float(awb_blue_gain))
            else:
                if awb_mode not in LEGACY_AWB_MODES:
                    self.logger.warning(
                        f"Unknown awb_mode '{awb_mode}', falling back to auto")
                    awb_mode = 'auto'
                self.camera.awb_mode = LEGACY_AWB_MODES[awb_mode]
            self.camera.sensor_mode = 0
            self.camera.exposure_compensation = exp_compensation
            # Legacy stack never flipped; 'auto' keeps that. Explicit
            # [Camera] rotation = 0|180 is applied directly.
            if str(rotation).strip().lower() in ('0', '180'):
                self.camera.rotation = int(str(rotation).strip())

            self.frame_width = self.camera.resolution[0]
            self.frame_height = self.camera.resolution[1]

            if self.frame_width != resolution[0] or self.frame_height != resolution[1]:
                message = (f"The actual frame size ({self.frame_width}x{self.frame_height}) "
                           f"differs from the expected resolution ({resolution[0]}x{resolution[1]}).")
                self.logger.warning(message)

            # Set optional camera parameters (refer to PiCamera docs)
            for (arg, value) in kwargs.items():
                setattr(self.camera, arg, value)

            # Initialize the stream
            self.rawCapture = PiRGBArray(self.camera, size=resolution)
            self.stream = self.camera.capture_continuous(self.rawCapture,
                                                         format="bgr",
                                                         use_video_port=True)

        except Exception as e:
            self.logger.error(f"Failed to initialize PiCamera: {e}", exc_info=True)
            raise

        self.frame = None
        self.stopped = Event()
        self.thread = Thread(target=self.update, name=self.name, args=())
        self.thread.daemon = True  # Thread will close when main program exits

    def start(self):
        # Start the thread to read frames from the video stream
        self.thread.start()
        return self

    def update(self):
        try:
            for f in self.stream:
                self.frame = f.array
                self.rawCapture.truncate(0)

                if self.stopped.is_set():
                    break
        except Exception as e:
            self.logger.error(f"Exception in PiCameraStream update loop: {e}", exc_info=True)

        finally:
            self.stream.close()
            self.rawCapture.close()
            self.camera.close()

    def read(self):
        # return the frame most recently read
        return self.frame

    def read_with_metadata(self, **kwargs):
        # legacy picamera exposes no per-frame capture metadata
        return self.frame, None

    def set_camera_controls(self, params: dict) -> bool:
        self.logger.warning("Live camera control updates are not supported on "
                            "legacy picamera; restart required to apply changes")
        return False

    def stop(self):
        # Signal the thread to stop
        self.stopped.set()

        # Wait for the thread to finish
        self.thread.join()


# overarching class to determine which stream to use
class VideoStream:
    """
    Unified video stream interface that automatically selects the appropriate
    camera backend based on platform and configuration.

    Camera type options:
        - 'rpi': Force Raspberry Pi camera (PiCamera2 or legacy)
        - 'usb': Force USB webcam
        - 'auto': Auto-detect best available camera (Pi camera preferred on RPi)

    On non-Linux systems (Windows/Mac), automatically uses USB webcam regardless
    of camera_type setting.
    """

    def __init__(self, src=0, resolution=(416, 320), exp_compensation=-2, camera_type='auto',
                 awb_mode='auto', awb_red_gain=2.0, awb_blue_gain=2.0, **kwargs):
        self.logger = LogManager.get_logger(__name__)
        self.platform_info = get_platform_info()
        self.frame_height = None
        self.frame_width = None
        self.stream = None

        # Resolve effective camera type based on platform
        effective_camera_type = self._resolve_camera_type(camera_type)
        self.logger.info(
            f"Camera selection: requested='{camera_type}', effective='{effective_camera_type}', "
            f"platform={self.platform_info['system']}, is_rpi={self.platform_info['is_rpi']}, "
            f"picamera_version={self.platform_info['picamera_version']}"
        )

        # Initialize the appropriate stream
        init_error = None

        if effective_camera_type == 'rpi':
            init_error = self._init_rpi_camera(src, resolution, exp_compensation,
                                               awb_mode=awb_mode,
                                               awb_red_gain=awb_red_gain,
                                               awb_blue_gain=awb_blue_gain,
                                               **kwargs)

        elif effective_camera_type == 'usb':
            init_error = self._init_usb_camera(src, resolution)

        else:
            raise ValueError(f"Unsupported camera type: {effective_camera_type}")

        # Verify stream was initialized
        if self.stream is None:
            error_msg = "Failed to initialize any camera stream"
            if init_error:
                error_msg += f": {init_error}"
            self.logger.error(error_msg)
            raise RuntimeError(error_msg)

        # Set frame dimensions from the initialized stream
        self.frame_width = self.stream.frame_width
        self.frame_height = self.stream.frame_height

        # Camera model name (e.g. 'imx296') for image EXIF; None on webcams
        self.camera_model = getattr(self.stream, 'camera_model', None)

    def _resolve_camera_type(self, camera_type: str) -> str:
        """
        Resolve the effective camera type based on platform.

        Note: 'auto' makes a single selection based on platform detection - it does NOT
        attempt fallback between camera types, as this can cause resource locking issues
        (e.g., libcamera holding /dev/video* devices after a failed Pi camera init).
        """
        camera_type = camera_type.lower().strip()

        # Non-Linux systems always use USB
        if self.platform_info['system'] != 'Linux':
            if camera_type == 'rpi':
                self.logger.warning(
                    f"RPi camera requested but running on {self.platform_info['system']}. "
                    f"Using USB webcam instead."
                )
            return 'usb'

        # Handle 'auto' - make a single decision, no fallback attempts
        if camera_type == 'auto':
            if self.platform_info['is_rpi'] and self.platform_info['picamera_version']:
                self.logger.info("Auto mode on RPi with picamera available: selecting RPi camera")
                return 'rpi'
            else:
                self.logger.info("Auto mode: selecting USB camera (not RPi or no picamera library)")
                return 'usb'

        return camera_type

    def _init_rpi_camera(self, src, resolution, exp_compensation, **kwargs) -> Optional[str]:
        """Initialize Raspberry Pi camera. Returns error message on failure, None on success."""
        picamera_version = self.platform_info['picamera_version']

        if picamera_version is None:
            msg = "No PiCamera library available (neither picamera2 nor legacy picamera)"
            self.logger.error(msg)
            return msg

        if picamera_version == 'picamera2':
            try:
                self.stream = PiCamera2Stream(
                    src=src,
                    resolution=resolution,
                    exp_compensation=exp_compensation,
                    **kwargs
                )
                return None
            except Exception as e:
                self.logger.error(f"PiCamera2Stream initialization failed: {e}", exc_info=True)
                return str(e)

        elif picamera_version == 'legacy':
            try:
                self.stream = PiCameraStream(
                    resolution=resolution,
                    exp_compensation=exp_compensation,
                    **kwargs
                )
                return None
            except Exception as e:
                self.logger.error(f"PiCameraStream initialization failed: {e}", exc_info=True)
                return str(e)

        return f"Unknown picamera version: {picamera_version}"

    def _init_usb_camera(self, src, resolution) -> Optional[str]:
        """Initialize USB webcam. Returns error message on failure, None on success."""
        # Determine video source based on platform
        if self.platform_info['system'] == 'Linux':
            video_src = src if isinstance(src, str) else '/dev/video0'
        else:
            video_src = src if isinstance(src, int) else 0

        try:
            self.stream = WebcamStream(src=video_src, resolution=resolution)
            return None
        except Exception as e:
            self.logger.error(f"WebcamStream initialization failed: {e}", exc_info=True)
            return str(e)

    def start(self):
        """Start the threaded video stream."""
        return self.stream.start()

    def update(self):
        """Grab the next frame from the stream."""
        self.stream.update()

    def read(self):
        """Return the current frame."""
        return self.stream.read()

    def read_with_metadata(self, **kwargs):
        """Return (frame, capture_metadata); metadata is None on backends without it."""
        return self.stream.read_with_metadata(**kwargs)

    @property
    def last_frame_at(self):
        """time.monotonic() of the last frame the camera delivered, or None
        when the backend does not track it."""
        return getattr(self.stream, 'last_frame_at', None)

    def set_camera_controls(self, params: dict) -> bool:
        """Live-apply white balance / exposure controls where the backend
        supports it (PiCamera2 only). Returns False otherwise."""
        if self.stream is None or not hasattr(self.stream, 'set_camera_controls'):
            self.logger.warning("Live camera control updates are not supported "
                                "on this camera backend")
            return False
        return self.stream.set_camera_controls(params)

    def set_exposure_override(self, exposure_us=None, gain=None) -> bool:
        """Shutter cap / gain limit (PiCamera2 only). Returns False otherwise."""
        if self.stream is None or not hasattr(self.stream, 'set_exposure_override'):
            return False
        return self.stream.set_exposure_override(exposure_us, gain)

    def restarts_itself(self):
        """True when the backend is restarting a lost stream by itself
        (PiCamera2 with its capture thread alive)."""
        check = getattr(self.stream, 'restarts_itself', None)
        return bool(check and check())

    def stop(self):
        """Stop the thread and release any resources."""
        if self.stream:
            self.stream.stop()


