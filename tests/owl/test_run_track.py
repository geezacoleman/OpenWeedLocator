"""The track kept for the map runs with detection, not with image recording.

A real Owl with its position pushed the way the controller does. The rules
for what makes a run are in tests/unit/test_detection_log.py.
"""

import json
import time

M = 1 / 111_195


def drive(r, start, metres, step=6):
    for m in range(start, start + metres, step):
        r.owl.dash._handle_gps_update({'latitude': -33.0 + m * M, 'longitude': 151.0,
                                       'speed_kmh': 20.0, 'age_s': 0.5})
        time.sleep(0.3)


def test_detection_alone_leaves_a_track(rig, owl_home):
    runs = owl_home / 'maps' / 'runs'
    r = rig(dash='standalone', spray=False)
    drive(r, 0, 36)
    assert not runs.exists(), 'a track was kept with detection off'

    r.spray_on()
    assert not r.owl._image_sample_enable
    drive(r, 36, 90)
    r.command('set_detection_enable', value=False)
    r.wait_for(lambda: not r.owl.run_track.recording, 'the run to end')
    r.owl.run_track.stop()

    folder, = runs.iterdir()
    track = [json.loads(line) for line in (folder / 'track.jsonl').read_text().splitlines()]
    along = [round((row['lat'] + 33.0) / M) for row in track]
    # From where the rig was when detection came on, not from the gate
    assert along[0] in (30, 36) and along == sorted(along) and along[-1] >= 108
    assert track[-1]['speed'] == 20.0
    assert json.loads((folder / 'run.json').read_text())['owl'] == r.owl.dash.device_id
