#!/usr/bin/env python
"""Green-on-Green weed detection using Ultralytics YOLO.

Supports both detection and segmentation models in NCNN or PyTorch format.
NCNN is the recommended format for Raspberry Pi (fastest on ARM CPU).

Hybrid mode: YOLO identifies crop at low resolution, then GreenOnBrown
runs ExHSV at full resolution on non-crop areas to find weeds.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

try:
    from ultralytics import YOLO
except ImportError:
    YOLO = None

from utils.paths import home_dir

logger = logging.getLogger(__name__)

# Under the OWL home (utils/paths.py), so tracking works regardless of cwd
# (systemd sets WorkingDirectory, but manual/script launches may not).
TRACKER_YAML = str(home_dir('config', 'bytetrack_owl.yaml'))

# The BYTETracker attribute that holds how many frames a lost track is kept.
# ultralytics 8.4.38 renamed max_time_lost to max_frames_lost; writing the old
# name on a newer version is silent and track_buffer never changes.
LOST_FRAMES_ATTRS = ('max_frames_lost', 'max_time_lost')


def pt_class_names(path):
    """The class names inside a .pt, in class order. Loads the file."""
    names = YOLO(str(path)).names
    return [names[i] for i in sorted(names)]


class GreenOnGreen:
    def __init__(self, model_path='models', confidence=0.5, detect_classes=None,
                 hybrid_mode=False, inference_resolution=320, crop_buffer_px=20,
                 tracking_enabled=False, crop_stabilizer=None,
                 detection_persist_frames=0, tracker_params=None, map_classes=None):
        """
        Args:
            model_path: Path to NCNN model dir, .pt file, or parent dir containing models.
            confidence: Detection confidence threshold (0.0-1.0).
            detect_classes: List of class names to act on (None = all).
            map_classes: List of class names to record on the map (None = the
                same as detect_classes). A class only listed here is never acted on.
            hybrid_mode: If True, use YOLO for crop masking + GreenOnBrown for weed detection.
            inference_resolution: YOLO input resolution for hybrid mode (lower = faster).
            crop_buffer_px: Dilation buffer around detected crop in pixels (hybrid mode).
        """
        if YOLO is None:
            raise ImportError(
                "ultralytics is required for Green-on-Green detection but is not installed. "
                "Install with: pip install -r requirements-gog.txt"
            )

        self.model_path = Path(model_path)
        self.confidence = confidence
        self.hybrid_mode = hybrid_mode
        self.inference_resolution = inference_resolution
        self.crop_buffer_px = crop_buffer_px
        self._model_filename = ''
        self.backend = 'cpu'          # 'hailo' when a Hailo folder is loaded
        self.model = self._load_model()
        self.task = self.model.task  # 'detect' or 'segment'
        self.detection_mask = None  # Combined binary mask, set after inference (seg only)

        # Map class names to IDs after model is loaded
        self._detect_names, self._map_names = detect_classes, map_classes
        self._resolve_class_lists()
        # Before the first track() call, so it runs ahead of the tracker's own
        # callback and sees the detections the tracker is about to drop
        self.model.add_callback('on_predict_postprocess_end', self._keep_raw_results)

        # Tracking state (ByteTrack via model.track())
        self.tracking_enabled = tracking_enabled
        self._crop_stabilizer = crop_stabilizer
        self.detection_persist_frames = detection_persist_frames
        # ByteTrack params from config — the tracker object only exists after
        # the first model.track() call, so these are applied lazily.
        self._pending_tracker_params = dict(tracker_params) if tracker_params else None
        # Raw detection attributes (populated each frame when tracking enabled)
        self.last_track_ids = []
        self.last_raw_boxes = []
        self.last_class_ids = []
        self.last_confidences = []

        # Hybrid mode: create internal GreenOnBrown, dilation kernel, thread pool
        self._gob = None
        self._dilate_kernel = None
        self._executor = None
        if self.hybrid_mode:
            from utils.greenonbrown import GreenOnBrown
            self._gob = GreenOnBrown(algorithm='exhsv')
            self._dilate_kernel = self._build_dilate_kernel(crop_buffer_px)
            self._executor = ThreadPoolExecutor(max_workers=1)
            logger.info(f'Hybrid mode enabled: YOLO crop mask + ExHSV weed detection, '
                        f'buffer={crop_buffer_px}px, imgsz={inference_resolution}')

        logger.info(f'GreenOnGreen initialized: task={self.task}, '
                     f'classes={list(self.model.names.values())}, '
                     f'filtering={detect_classes or "all"}')

    @staticmethod
    def _infer_task(name, model_path=None):
        """Infer YOLO task from filename or metadata.yaml."""
        if '-seg' in name.lower() or '_seg' in name.lower():
            return 'segment'
        # Fall back to metadata.yaml inside NCNN model directories
        if model_path is not None:
            meta = Path(model_path) / 'metadata.yaml'
            if meta.exists():
                try:
                    with open(meta) as f:
                        for line in f:
                            if line.startswith('task:'):
                                task = line.split(':', 1)[1].strip()
                                if task:
                                    logger.info(f'Task "{task}" read from metadata.yaml')
                                    return task
                except Exception:
                    pass
        return None

    def _load_model(self):
        """Load YOLO model -- supports NCNN dirs, Hailo dirs and .pt files.

        owl.py picks the build (utils/model_catalog.py) and passes it here;
        the folder scan below is for a model_path set by hand."""
        if self.model_path.is_dir():
            # Check if this IS an NCNN model dir (has .param + .bin)
            if list(self.model_path.glob('*.param')):
                logger.info(f'Using NCNN model: {self.model_path.name}')
                self._model_filename = self.model_path.name
                task = self._infer_task(self.model_path.name, self.model_path)
                return YOLO(str(self.model_path), task=task)

            # A Hailo export (.hef + metadata.yaml). Ultralytics' Hailo backend
            # runs it on the accelerator; it recognises the format by the
            # folder name only, hence the check.
            if list(self.model_path.glob('*.hef')):
                if '_hailo_model' not in self.model_path.name.lower():
                    raise ValueError(f'{self.model_path.name} holds a .hef but its name does not end '
                                     f'in _hailo_model, so it cannot be loaded as a Hailo model')
                logger.info(f'Using Hailo model: {self.model_path.name}')
                self._model_filename = self.model_path.name
                self.backend = 'hailo'
                task = self._infer_task(self.model_path.name, self.model_path)
                return YOLO(str(self.model_path), task=task)

            # A folder, not a chosen model: NCNN subdirs first, then .pt files,
            # each by name. Unsorted directory order differs between units, so
            # two OWLs with the same files used to boot on different models.
            ncnn_dirs = sorted(d for d in self.model_path.iterdir()
                               if d.is_dir() and list(d.glob('*.param')))
            if ncnn_dirs:
                selected = ncnn_dirs[0]
                logger.info(f'Using NCNN model: {selected.name}')
                self._model_filename = selected.name
                task = self._infer_task(selected.name, selected)
                return YOLO(str(selected), task=task)

            pt_files = sorted(self.model_path.glob('*.pt'))
            if pt_files:
                logger.info(f'Using PyTorch model: {pt_files[0].name}')
                self._model_filename = pt_files[0].name
                task = self._infer_task(pt_files[0].name)
                return YOLO(str(pt_files[0]), task=task)

            raise FileNotFoundError(f'No YOLO models found in {self.model_path}')

        elif self.model_path.exists():
            logger.info(f'Using model: {self.model_path.name}')
            self._model_filename = self.model_path.name
            task = self._infer_task(self.model_path.name)
            return YOLO(str(self.model_path), task=task)

        raise FileNotFoundError(f'Model path does not exist: {self.model_path}')

    def close(self):
        """Let go of the model now. A Hailo model holds the accelerator until
        it is garbage-collected, and a second one cannot open it meanwhile:
        call this before loading another Hailo model."""
        if self._executor:
            self._executor.shutdown(wait=False)
            self._executor = None
        self.model = None
        import gc
        gc.collect()

    @property
    def _imgsz_kwargs(self):
        """imgsz for hybrid predict/track. A Hailo model has one fixed input
        size compiled in, so it is never resized to inference_resolution."""
        return {} if self.backend == 'hailo' else {'imgsz': self.inference_resolution}

    def named_classes(self, class_names):
        """class_names with 'class 5' as this model's own name for class 5. A
        class chosen while the model only had numbers stays chosen once it has
        names: an unknown class would widen the filter to every class."""
        known = {v.lower() for v in self.model.names.values()}
        numbered = {f'class {k}': v for k, v in self.model.names.items()}
        return [n if n.strip().lower() in known else numbered.get(n.strip().lower(), n)
                for n in class_names]

    def _resolve_classes(self, class_names):
        """Map class names to model class IDs: None for all classes (no names
        given), [] when none of the names are in this model."""
        if not class_names:
            return None

        name_to_id = {v.lower(): k for k, v in self.model.names.items()}
        ids = []
        for name in self.named_classes(class_names):
            name_lower = name.strip().lower()
            if name_lower in name_to_id:
                ids.append(name_to_id[name_lower])
            else:
                logger.warning(f"Class '{name}' not found in model. "
                               f"Available: {list(self.model.names.values())}")

        return ids

    # Two lists: classes acted on (_detect_class_ids; in hybrid, the crop to
    # mask out) and classes recorded on the map (_map_class_ids). Only the
    # first may reach an output or the crop mask.
    #   _detect_class_ids  None = every class, [] = nothing (see classes_unknown)
    #   _map_class_ids     None = not set: the same classes as acted on
    hybrid_mode = False
    _detect_names = None
    _map_names = None
    _detect_class_ids = None
    _map_class_ids = None
    _last_results = ()
    _raw_results = ()

    def _resolve_class_lists(self):
        self._detect_class_ids = self._resolve_classes(self._detect_names)
        self._map_class_ids = self._resolve_classes(self._map_names)

    @property
    def missing_classes(self):
        """Names chosen to act on that this model does not have."""
        known = {v.lower() for v in self.model.names.values()}
        return [n for n in self.named_classes(self._detect_names or [])
                if n.strip().lower() not in known]

    @property
    def classes_unknown(self):
        """Classes were chosen and this model has none of them. inference()
        then returns no detections, in hybrid too, where no crop could be
        masked."""
        return self._detect_class_ids is not None and not self._detect_class_ids

    def _keep_raw_results(self, predictor):
        self._raw_results = list(predictor.results)

    def acts_on(self, class_id):
        """Is this a class to act on (in hybrid: crop to mask out)?"""
        return self._detect_class_ids is None or class_id in self._detect_class_ids

    def maps(self, class_id):
        """Is this a class to record on the map?"""
        if self._map_class_ids is None:
            # In hybrid the classes acted on are the crop, not what to map
            return not self.hybrid_mode and self.acts_on(class_id)
        return class_id in self._map_class_ids

    @property
    def _model_classes(self):
        """The classes= filter for the model: both lists, or None for all."""
        if self._detect_class_ids is None:
            return None
        return self._detect_class_ids + [i for i in self._map_class_ids or ()
                                         if i not in self._detect_class_ids]

    def _acting(self, result):
        """The result with only the detections to act on."""
        if self._detect_class_ids is None or not len(result.boxes):
            return result
        classes = result.boxes.cls
        keep = [i for i in range(len(result.boxes)) if self.acts_on(int(classes[i]))]
        return result if len(keep) == len(result.boxes) else result[keep]

    def detections(self):
        """Everything the model found on the last frame, acted on or not, as
        dicts: cls, conf, box [x, y, w, h], track_id (None if untracked). For
        the map, which reads it after the outputs are scheduled. Filter with
        maps(); with tracking on, pass it the smoothed class."""
        found = []
        for result in self._last_results:
            boxes = result.boxes
            if not len(boxes):
                continue
            ids = boxes.id.tolist() if boxes.id is not None and len(boxes.id) else None
            rows = zip(boxes.xyxy.tolist(), boxes.cls.tolist(), boxes.conf.tolist())
            for i, (corners, cls, conf) in enumerate(rows):
                x1, y1, x2, y2 = map(int, corners)
                found.append({'cls': int(cls), 'conf': conf, 'box': [x1, y1, x2 - x1, y2 - y1],
                              'track_id': int(ids[i]) if ids else None})
        return found

    def _build_dilate_kernel(self, px):
        """Build elliptical dilation kernel for crop buffer."""
        if px <= 0:
            return None
        size = 2 * px + 1
        return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))

    def set_crop_buffer(self, px):
        """Update crop buffer and rebuild kernel (only if value changed)."""
        if px == self.crop_buffer_px:
            return
        self.crop_buffer_px = px
        self._dilate_kernel = self._build_dilate_kernel(px)
        logger.info(f'Crop buffer updated to {px}px')

    @staticmethod
    def _build_crop_mask(results, h, w):
        """Build crop mask from a single frame's YOLO results (no stabilization)."""
        mask = np.zeros((h, w), dtype=np.uint8)
        for result in results:
            if result.masks is not None:
                contours_full = [c.astype(np.int32).reshape(-1, 1, 2)
                                 for c in result.masks.xy]
                cv2.drawContours(mask, contours_full, -1, 255, -1)
            elif len(result.boxes):
                for box in result.boxes:
                    x1, y1, x2, y2 = map(int, box.xyxy[0])
                    cv2.rectangle(mask, (x1, y1), (x2, y2), 255, -1)
        return mask

    # Track stability presets — map user-facing names to ByteTrack params.
    # Higher stability = lower association thresholds (keep matching weak
    # detections), longer buffer, and HIGHER match_thresh. match_thresh is a
    # cost limit on (1 - IoU): higher = more lenient matching, which keeps
    # IDs alive through camera vibration on small boxes.
    TRACK_STABILITY_PRESETS = {
        'low': {
            'track_high_thresh': 0.3,
            'track_low_thresh': 0.15,
            'new_track_thresh': 0.3,
            'track_buffer': 30,
            'match_thresh': 0.7,
        },
        'medium': {
            'track_high_thresh': 0.2,
            'track_low_thresh': 0.05,
            'new_track_thresh': 0.2,
            'track_buffer': 60,
            'match_thresh': 0.8,
        },
        'high': {
            'track_high_thresh': 0.15,
            'track_low_thresh': 0.05,
            'new_track_thresh': 0.15,
            'track_buffer': 90,
            'match_thresh': 0.9,
        },
    }

    def _set_tracker_args(self, params):
        """Set ByteTrack params on live trackers. Returns True if applied.

        BYTETracker reads thresholds from tracker.args (an
        IterableSimpleNamespace built from the tracker yaml), not from
        attributes on the tracker instance itself. track_buffer additionally
        feeds the lost-frames limit (LOST_FRAMES_ATTRS), computed once in
        __init__, so it must be set explicitly. Tracks are NOT reset — params
        take effect from the next frame without losing existing IDs.
        """
        if not (hasattr(self.model, 'predictor') and self.model.predictor):
            return False
        trackers = getattr(self.model.predictor, 'trackers', [])
        if not trackers:
            return False

        for tracker in trackers:
            for key, value in params.items():
                if hasattr(tracker.args, key):
                    setattr(tracker.args, key, value)
                if key == 'track_buffer':
                    attr = next((a for a in LOST_FRAMES_ATTRS if hasattr(tracker, a)), None)
                    if attr:
                        setattr(tracker, attr, int(value))
                    else:
                        logger.warning('ByteTrack has no lost-frames limit this OWL knows '
                                       f'({", ".join(LOST_FRAMES_ATTRS)}): track_buffer '
                                       'is not applied. Check the ultralytics version.')
        return True

    def _apply_pending_tracker_params(self):
        """Apply queued ByteTrack params once trackers exist."""
        if not self._pending_tracker_params:
            return
        if self._set_tracker_args(self._pending_tracker_params):
            logger.info(f'Applied tracker params: {self._pending_tracker_params}')
            self._pending_tracker_params = None

    def update_tracker_params(self, stability_level):
        """Update ByteTrack params at runtime from a stability preset.

        Args:
            stability_level: 'low', 'medium', or 'high'
        """
        preset = self.TRACK_STABILITY_PRESETS.get(stability_level)
        if not preset:
            logger.warning(f"Unknown track stability level: {stability_level}")
            return
        self.update_tracker_params_direct(preset)

    def update_tracker_params_direct(self, params):
        """Update ByteTrack params at runtime from a dict of individual values.

        If the tracker doesn't exist yet (no track call made), params are
        queued and applied right after the first model.track() call.

        Args:
            params: dict with keys like 'track_high_thresh', 'match_thresh', etc.
        """
        if self._set_tracker_args(params):
            logger.info(f"Tracker params updated: {params}")
        else:
            self._pending_tracker_params = {**(self._pending_tracker_params or {}),
                                            **params}
            logger.info(f"Tracker params queued (will apply on next track call): {params}")

    def get_lost_tracks(self, max_age=None):
        """Read Kalman-predicted positions for lost tracks from ByteTrack.

        ByteTrack internally maintains lost_stracks with Kalman-predicted
        positions updated every frame. This exposes them for detection
        persistence — boxes continue through YOLO flicker.

        Args:
            max_age: Max frames since last match (None = no limit).

        Returns:
            List of dicts: [{'track_id', 'xyxy', 'cls', 'score', 'age'}]
        """
        if not (hasattr(self.model, 'predictor') and self.model.predictor):
            return []
        trackers = getattr(self.model.predictor, 'trackers', [])
        if not trackers:
            return []

        tracker = trackers[0]  # single-stream
        lost = []
        try:
            for strack in tracker.lost_stracks:
                age = tracker.frame_id - strack.end_frame
                if max_age is not None and age > max_age:
                    continue
                xyxy = strack.xyxy
                lost.append({
                    'track_id': strack.track_id,
                    'xyxy': xyxy,
                    'cls': int(strack.cls),
                    'score': float(strack.score),
                    'age': age,
                })
        except Exception:
            # Defensive — Ultralytics internal API may change
            pass
        return lost

    def reset_tracker(self):
        """Reset ByteTrack state and tracking layers. Call when detection toggled off."""
        self.last_track_ids = []
        self.last_raw_boxes = []
        self.last_class_ids = []
        self.last_confidences = []
        self._last_results = self._raw_results = ()
        if self._crop_stabilizer:
            self._crop_stabilizer.reset()
        # Reset ByteTrack internal state
        if hasattr(self.model, 'predictor') and self.model.predictor is not None:
            for tracker in getattr(self.model.predictor, 'trackers', []):
                tracker.reset()

    def update_detect_classes(self, class_names):
        """Hot-update detect_classes filter without reloading the model."""
        self._detect_names = class_names
        self._resolve_class_lists()
        logger.info(f'detect_classes updated: {class_names} -> IDs {self._detect_class_ids}')

    def update_map_classes(self, class_names):
        """Hot-update the classes recorded on the map."""
        self._map_names = class_names
        self._resolve_class_lists()
        logger.info(f'map_classes updated: {class_names} -> IDs {self._map_class_ids}')

    @property
    def class_names(self):
        """Return dict of {id: name} from loaded model."""
        return self.model.names

    def inference(self, image, confidence=0.5, show_display=False,
                  filter_id=None, label='WEED', build_mask=False,
                  # Hybrid params (ignored in non-hybrid mode):
                  exg_min=30, exg_max=250, hue_min=30, hue_max=90,
                  saturation_min=30, saturation_max=255,
                  brightness_min=5, brightness_max=200,
                  min_detection_area=1, invert_hue=False):
        """
        Run YOLO inference. Returns same tuple as GreenOnBrown.

        In hybrid mode, runs YOLO to find crop, masks it out, then runs
        GreenOnBrown ExHSV on the remaining area to find weeds.

        Args:
            image: BGR numpy array.
            confidence: Detection confidence threshold.
            show_display: If True, return annotated image copy.
            filter_id: Unused, kept for API compatibility.
            label: Fallback label for display.
            build_mask: If True and model is segmentation, build self.detection_mask
                        for zone-based actuation. Skipped when False to save CPU.
            exg_min..invert_hue: GreenOnBrown params, only used in hybrid mode.

        Returns:
            (contours, boxes, weed_centres, image_out)
            - contours: mask polygons (segmentation) or None (detection)
            - boxes: list of [x, y, w, h]
            - weed_centres: list of [cx, cy]
            - image_out: annotated image if show_display, else original image
        """
        if self.hybrid_mode:
            return self._hybrid_inference(
                image, confidence, show_display,
                exg_min=exg_min, exg_max=exg_max,
                hue_min=hue_min, hue_max=hue_max,
                saturation_min=saturation_min, saturation_max=saturation_max,
                brightness_min=brightness_min, brightness_max=brightness_max,
                min_detection_area=min_detection_area, invert_hue=invert_hue
            )

        # --- Pure GoG mode ---
        self.detection_mask = None  # Reset each frame

        # Read once: the dashboard thread can switch tracking while the model
        # runs, and one frame must be handled one way
        tracking = self.tracking_enabled
        if tracking:
            # Track ALL classes — ClassSmoother in owl.py does class filtering
            results = self.model.track(
                source=image,
                conf=confidence,
                persist=True,
                tracker=TRACKER_YAML,
                verbose=False,
                device='cpu'
            )
            self._apply_pending_tracker_params()
        else:
            # tracker is named here too: the library rebuilds the model when
            # it changes between calls, and a Hailo model cannot be opened twice
            results = self.model.predict(
                source=image,
                conf=confidence,
                classes=self._model_classes,
                tracker=TRACKER_YAML,
                verbose=False,
                device='cpu'
            )
        self._last_results = results

        boxes = []
        weed_centres = []
        contours = None
        track_ids = []
        raw_class_ids = []
        raw_confidences = []

        for result in results:
            has_ids = (tracking
                       and result.boxes.id is not None
                       and len(result.boxes.id) > 0)

            # Classes only wanted for the map stop here. So does everything
            # else not acted on (e.g. crop) on zero-track frames: ultralytics
            # keeps the RAW detections when ByteTrack returns no activated
            # tracks (track.py: `if len(tracks) == 0: continue`), and tracking
            # mode runs without a classes= filter. Tracked frames are filtered
            # in owl.py, by the smoothed class.
            if not has_ids:
                result = self._acting(result)

            # Process bounding boxes (works for both detect and segment)
            for i, box in enumerate(result.boxes):
                x1, y1, x2, y2 = map(int, box.xyxy[0])
                w, h = x2 - x1, y2 - y1
                boxes.append([x1, y1, w, h])
                weed_centres.append([x1 + w // 2, y1 + h // 2])

                if has_ids:
                    track_ids.append(int(result.boxes.id[i]))
                    raw_class_ids.append(int(box.cls[0]))
                    raw_confidences.append(float(box.conf[0]))

            # Extract mask contours for segmentation models
            if result.masks is not None:
                contours = [c.astype(np.int32).reshape(-1, 1, 2)
                            for c in result.masks.xy]

                # Only build combined binary mask when zone actuation needs it.
                # Never from a tracked frame: that still holds every class.
                if build_mask and not has_ids:
                    self.detection_mask = np.zeros(image.shape[:2], dtype=np.uint8)
                    cv2.drawContours(self.detection_mask, contours, -1, 255, -1)

        # Store raw tracking data for owl.py's ClassSmoother
        self.last_track_ids = track_ids
        self.last_raw_boxes = list(boxes)
        self.last_class_ids = raw_class_ids
        self.last_confidences = raw_confidences

        if show_display:
            image_out = image.copy()

            # Draw segmentation masks if available
            if contours is not None:
                overlay = image_out.copy()
                for contour in contours:
                    cv2.drawContours(overlay, [contour], -1, (0, 255, 0), -1)
                cv2.addWeighted(overlay, 0.3, image_out, 0.7, 0, image_out)

            # Draw bounding boxes + labels (green if tracked, red if not)
            for i, box_data in enumerate(boxes):
                x, y, w, h = box_data
                conf_val = float(result.boxes[i].conf[0]) if i < len(result.boxes) else confidence
                cls_id = int(result.boxes[i].cls[0]) if i < len(result.boxes) else 0
                cls_name = self.model.names.get(cls_id, label)

                has_track = (tracking and i < len(track_ids)
                             and track_ids[i] is not None)
                if has_track:
                    box_label = f'ID{track_ids[i]} {int(conf_val * 100)}% {cls_name}'
                    box_color = (0, 200, 0)   # green — tracked
                else:
                    box_label = f'{int(conf_val * 100)}% {cls_name}'
                    box_color = (0, 0, 255)   # red — untracked

                cv2.rectangle(image_out, (x, y), (x + w, y + h), box_color, 2)
                cv2.putText(image_out, box_label, (x, y - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 0), 2)

            return contours, boxes, weed_centres, image_out

        return contours, boxes, weed_centres, image

    def _hybrid_inference(self, image, confidence, show_display,
                          exg_min=30, exg_max=250, hue_min=30, hue_max=90,
                          saturation_min=30, saturation_max=255,
                          brightness_min=5, brightness_max=200,
                          min_detection_area=1, invert_hue=False):
        """
        Hybrid pipeline: YOLO crop mask + ExHSV weed detection (parallel).

        ExHSV runs on the full (unmasked) image in a background thread while
        YOLO runs on the main thread. Both YOLO (NCNN) and ExHSV (OpenCV/NumPy)
        release the GIL, so they achieve true parallelism on separate cores.

        Step 1: Submit ExHSV on full image to thread pool
        Step 2: YOLO predict on main thread (the bottleneck)
        Step 3: Build crop_mask at full resolution from masks.xy or boxes.xyxy
        Step 4: Dilate crop_mask by buffer
        Step 5: Wait for ExHSV result
        Step 6: Filter out any detections whose centre falls in crop mask
        Step 7: Visualization (if show_display)
        """
        h_full, w_full = image.shape[:2]

        # Step 1: Submit ExHSV on full image to background thread
        exhsv_future = self._executor.submit(
            self._gob.inference,
            image,
            exg_min=exg_min, exg_max=exg_max,
            hue_min=hue_min, hue_max=hue_max,
            saturation_min=saturation_min, saturation_max=saturation_max,
            brightness_min=brightness_min, brightness_max=brightness_max,
            min_detection_area=min_detection_area,
            show_display=False,
            algorithm='exhsv',
            invert_hue=invert_hue
        )

        # Step 2: YOLO inference on main thread (imgsz handles resize)
        tracking = self.tracking_enabled      # read once, as in inference()
        self._raw_results = ()
        if tracking:
            results = self.model.track(
                source=image,
                conf=confidence,
                classes=self._model_classes,
                persist=True,
                tracker=TRACKER_YAML,
                **self._imgsz_kwargs,
                verbose=False,
                device='cpu'
            )
            self._apply_pending_tracker_params()
        else:
            results = self.model.predict(
                source=image,
                conf=confidence,
                classes=self._model_classes,
                tracker=TRACKER_YAML,
                **self._imgsz_kwargs,
                verbose=False,
                device='cpu'
            )

        # A mapped class that is not crop (a rock) must not be masked as crop
        self._last_results = results
        results = [self._acting(result) for result in results]

        # Step 3: Build crop mask at full resolution
        if tracking and self._crop_stabilizer:
            # Feed tracked crop detections to stabilizer for temporal persistence
            crop_track_ids = []
            crop_boxes_xyxy = []
            crop_contours = []

            for result in results:
                has_ids = (result.boxes.id is not None
                           and len(result.boxes.id) > 0)

                if result.masks is not None:
                    crop_contours.extend(
                        c.astype(np.int32).reshape(-1, 1, 2)
                        for c in result.masks.xy)

                for i, box in enumerate(result.boxes):
                    if has_ids:
                        crop_track_ids.append(int(result.boxes.id[i]))
                        crop_boxes_xyxy.append(list(map(int, box.xyxy[0])))

            if crop_track_ids:
                self._crop_stabilizer.update(
                    crop_track_ids,
                    crop_boxes_xyxy,
                    contours=crop_contours if crop_contours else None
                )
                crop_mask = self._crop_stabilizer.build_stabilized_mask(
                    (h_full, w_full))
            else:
                # No track IDs available — fall back to per-frame mask
                crop_mask = self._build_crop_mask(results, h_full, w_full)

            # Paint Kalman-predicted lost crop tracks into the mask
            # ByteTrack predicts where dropped crops moved — fills mask holes
            persist = self.detection_persist_frames
            lost_crops = self.get_lost_tracks(
                max_age=persist if persist > 0
                else (self._crop_stabilizer.max_age if self._crop_stabilizer else 3))
            for lc in lost_crops:
                if not self.acts_on(lc['cls']):
                    continue
                x1, y1, x2, y2 = [max(0, int(v)) for v in lc['xyxy']]
                x2, y2 = min(w_full, x2), min(h_full, y2)
                if x2 > x1 and y2 > y1:
                    crop_mask[y1:y2, x1:x2] = 255
        else:
            crop_mask = self._build_crop_mask(results, h_full, w_full)

        # While anything is tracked, a plant is left out of the results until
        # its second frame. Crop is masked from its first.
        untracked = [self._acting(raw) for raw, kept in zip(self._raw_results, self._last_results)
                     if len(raw.boxes) > len(kept.boxes)]
        if untracked:
            crop_mask |= self._build_crop_mask(untracked, h_full, w_full)

        # Step 4: Dilate crop mask by buffer
        crop_mask_undilated = crop_mask.copy() if show_display else None
        if self._dilate_kernel is not None and np.any(crop_mask):
            crop_mask = cv2.dilate(crop_mask, self._dilate_kernel)

        # Step 5: Wait for ExHSV result
        cnts, boxes, weed_centres, _ = exhsv_future.result()

        # Step 6: Safety filter — drop detections whose centre falls in crop mask
        from utils.greenonbrown import MAX_DETECTIONS
        filtered_boxes = []
        filtered_centres = []
        for i, centre in enumerate(() if self.classes_unknown else weed_centres):
            cx, cy = centre
            if 0 <= cy < h_full and 0 <= cx < w_full:
                if crop_mask[cy, cx] == 0:  # Not in crop zone
                    filtered_boxes.append(boxes[i])
                    filtered_centres.append(centre)

        # Cap after safety filter to limit downstream processing
        filtered_boxes = filtered_boxes[:MAX_DETECTIONS]
        filtered_centres = filtered_centres[:MAX_DETECTIONS]

        # Step 7: Visualization
        if show_display:
            image_out = image.copy()

            # Blue overlay on crop mask
            crop_overlay = image_out.copy()
            crop_overlay[crop_mask_undilated > 0] = (200, 150, 50)
            cv2.addWeighted(crop_overlay, 0.5, image_out, 0.5, 0, image_out)

            # Lighter blue on buffer zone (dilated - original)
            if self._dilate_kernel is not None:
                buffer_zone = cv2.subtract(crop_mask, crop_mask_undilated)
                if np.any(buffer_zone):
                    buffer_overlay = image_out.copy()
                    buffer_overlay[buffer_zone > 0] = (200, 180, 100)
                    cv2.addWeighted(buffer_overlay, 0.35, image_out, 0.65, 0, image_out)

            # Red boxes on weed detections
            for box_data in filtered_boxes:
                x, y, w, h = box_data
                cv2.rectangle(image_out, (x, y), (x + w, y + h), (0, 0, 255), 2)

            return cnts, filtered_boxes, filtered_centres, image_out

        return cnts, filtered_boxes, filtered_centres, image
