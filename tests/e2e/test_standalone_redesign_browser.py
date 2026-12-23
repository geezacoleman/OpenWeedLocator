"""Browser checks for the redesigned standalone dashboard (2026-10-12).

Runs the standalone Flask app with a mocked MQTT client and drives Playwright
at the kiosk sizes (EDATEC 7" 1024x600, Touch Display 2 1280x720, HMI3010
1280x800) and a phone (390x844):

  - no page scroll on the kiosk sizes; Dashboard controls fully on screen
    (Blanket spray, Live view, AI confidence and crop buffer steppers)
  - the first tab reads Dashboard; Live view opens the camera pop-up
  - Test nozzles: a numbered button per nozzle, greyed while spraying;
    holding one sends test_nozzles
  - every visible button is at least 44 px (gloves)
  - no ' · ' joining items anywhere in the visible text
  - Settings side list opens each panel; AI models shows "AI isn't
    installed" and Install AI when the OWL reports no AI
  - Tapping AI on a unit without AI keeps Colour and shows the notice
  - narrow: one column, tabs at the bottom, Settings list opens a page
  - Map only: the button on the Map tab, and what the screens say while it is
    on, once the spray switch has ended it and when it could not start

Run: python tests/e2e/test_standalone_redesign_browser.py
Set OWL_E2E_SHOTS=<dir> to keep screenshots (none are written otherwise).
Script only, like the other e2e checks (not collected by pytest).
"""

import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

REPO = Path(__file__).resolve().parents[2]
# Nothing this script runs may write into the checkout (tests/sandbox_home.py)
sys.path.insert(0, str(REPO / 'tests'))
import sandbox_home  # noqa: E402
sandbox_home.use()
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / 'controller' / 'standalone'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from redesign_checks import CHECK_JS, INSIDE_JS, add_map_runs, check_maps, fake_frame_jpeg  # noqa: E402

HOST = '127.0.0.1'
PORT = 8771
BASE_URL = f'http://{HOST}:{PORT}'
SHOTS = os.environ.get('OWL_E2E_SHOTS')

STATE = {
    'detection_enable': True, 'image_sample_enable': True, 'owl_running': True,
    'stream_active': False, 'detection_mode': 0, 'algorithm': 'exhsv',
    'resolution_width': 1456, 'resolution_height': 1088,
    'requested_resolution_width': 1456, 'requested_resolution_height': 1088,
    'resolution_clamped': False, 'rpi_version': 'rpi-5', 'allow_high_resolution': True,
    'model_available': False, 'available_models': ['weeds-wheat-v3_ncnn_model'], 'current_model': '',
    'model_classes': {}, 'detect_classes': [], 'tracking_enabled': False,
    'ai': {'cpu': {'installed': False}, 'hailo': {'present': False, 'chip': None, 'runtime': False},
           'accelerator': None},
    'session_metadata': {'crop': 'wheat', 'crop_season': 'winter', 'weather': 'dry',
                         'lighting': 'natural_sun', 'purpose': 'herbicide'},
    'capture': {'saved_count': 214, 'paused_slow': False, 'record_mode': 'images', 'min_speed_kmh': 1.0},
    'speed_kmh': 9.8, 'storage_free_mb': 9830, 'storage_warning': 'ok',
    'config_name': 'GENERAL_CONFIG.ini', 'sensitivity_level': 'medium',
    'relay_num': 8, 'nozzle_test': [],
    # Travel timing on the 30 cm nozzle distance nobody entered
    'offset_cm': 30.0, 'actuation_length_cm': 10.0, 'offset_configured': False,
    'actuation_source': 'device-gps', 'travel_timing': True,
    'track_params': {'track_high_thresh': 0.3, 'track_buffer': 30, 'match_thresh': 0.7, 'detection_persist_frames': 5},
}
FAKE = {}
TMP = Path(tempfile.mkdtemp(prefix='owl_e2e_'))
VIEWPORTS = ((1024, 600, '7in'), (1280, 720, 'td2'), (1280, 800, 'hmi'))
PANELS = ('colour', 'ai', 'camera', 'collection', 'profiles', 'nozzles', 'boom', 'noktura', 'maint', 'assistant')

def build_app():
    import logging
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    from utils import mqtt_manager as mm
    mm.DashMQTTSubscriber.start = lambda self: None
    import standalone as std

    dashboard = std.dashboard
    fake = MagicMock()
    fake.get_state.side_effect = lambda: dict(STATE)
    fake.get_weed_detect_indicator.return_value = False
    fake.get_image_write_indicator.return_value = False
    fake.get_cloud_connected.return_value = None
    fake.get_and_clear_errors.return_value = []
    fake._send_command.side_effect = lambda action, **kw: {'success': True}
    dashboard.mqtt_client = fake
    FAKE['mqtt'] = fake

    shutil.copy(REPO / 'config' / 'GENERAL_CONFIG.ini', TMP / 'GENERAL_CONFIG.ini')
    (TMP / 'CONTROLLER.ini').write_text('[Collect]\nlast_crop = wheat\n', encoding='utf-8')
    dashboard.controller_ini_path = str(TMP / 'CONTROLLER.ini')
    dashboard._get_active_config_path = lambda: 'config/GENERAL_CONFIG.ini'
    dashboard._resolve_config_path = lambda rel: str(TMP / os.path.basename(rel))
    dashboard._persist_config_change = lambda section, key, value: None
    dashboard.control_owl_service = lambda action: (True, f'mock {action}')
    dashboard.get_owl_service_state = lambda: {'active': STATE['owl_running'], 'sub_state': 'running'}
    # A recordings folder with one session so Data has a row
    save = TMP / 'rec'
    sess = save / '20261012' / 'session_191400'
    sess.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (sess / f'img_{i}.jpg').write_bytes(b'\xff\xd8' + b'0' * 2048)
    dashboard._get_save_directory = lambda: str(save)
    # A still field picture instead of the OWL's MJPEG stream
    from flask import Response
    frame = fake_frame_jpeg()
    std.app.view_functions['video_feed'] = lambda: Response(frame, mimetype='image/jpeg')
    return std.app


def serve(app):
    threading.Thread(target=lambda: app.run(host=HOST, port=PORT, debug=False, use_reloader=False,
                                            threaded=True), daemon=True).start()
    import urllib.request
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            urllib.request.urlopen(BASE_URL + '/api/collect/config', timeout=0.5)
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError('server did not start')


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f'standalone_{name}.png'))


def check_screen(page, label, problems, kiosk=True):
    res = page.evaluate(CHECK_JS)
    sc = res['scroll']
    if kiosk and (sc['h'] > sc['ih'] + 1 or sc['w'] > sc['iw'] + 1):
        problems.append(f'{label}: page scrolls {sc}')
    if not kiosk and sc['w'] > sc['iw'] + 1:
        problems.append(f'{label}: sideways scroll {sc}')
    if res['small']:
        problems.append(f'{label}: small targets {res["small"][:6]}')
    if res['dots']:
        problems.append(f'{label}: middle dots {res["dots"]}')


def check_models(browser, problems):
    """Add, Delete and Run on against the real routes: the first one asks for
    the hotspot password and gets the device token, a refusal shows the OWL's
    reason, and class names for the model in use load it again."""
    import json
    from utils.paths import home_dir
    models = home_dir('models')
    models.mkdir(parents=True, exist_ok=True)
    (models / 'weeds.pt').write_bytes(b'pt')
    (models / 'old.pt').write_bytes(b'pt')
    import standalone as std
    std.dashboard.token_reader = lambda: 'e2e-token'
    before = dict(STATE)
    STATE.update(algorithm='gog', current_model='weeds.pt', ai={
        'accelerator': 'cpu', 'cpu': {'installed': True}, 'hailo': {'present': False}, 'status': 'ok',
        'models': [{'name': n, 'builds': [{'file': f'{n}.pt', 'arch': 'cpu', 'size_mb': 1}, {'file': f'{n}_hailo_model',
                    'arch': 'hailo8', 'size_mb': 1}], 'run_on': 'auto', 'runs_on': r, 'will_run_on': 'cpu', 'warning': None}
                   for n, r in (('weeds', 'cpu'), ('old', None))]})
    page = browser.new_page(viewport={'width': 1280, 'height': 800})
    page.route('**/api/settings/token', lambda r: r.fulfill(
        status=200, content_type='application/json', body=json.dumps({'success': True, 'device_token': 'e2e-token'})))
    page.goto(BASE_URL + '/')
    page.click('#mainNav [data-view="settings"]')
    page.click('.ou-side [data-panel="ai"]')
    page.wait_for_selector('[data-ai="upload"]', state='attached')
    FAKE['mqtt']._send_command.reset_mock()
    page.set_input_files('[data-ai="upload"]', files=[{
        'name': 'weeds.json', 'mimeType': 'application/json', 'buffer': b'{"classes": ["thistle"]}'}])
    page.fill('.ou-modal input[type="password"]', 'hotspot-pass')
    page.click('.ou-modal [data-a="yes"]')
    page.wait_for_timeout(1200)
    if not (models / 'weeds.json').exists():
        problems.append('models: Add a model did not reach the OWL')
    sent = [(c.args[0], c.kwargs) for c in FAKE['mqtt']._send_command.call_args_list]
    if ('set_model', {'value': 'weeds'}) not in sent:
        problems.append(f'models: names for the model in use did not load it again, sent {sent}')
    answer = page.evaluate('''() => window.OwlUI.guardedFetch('/api/ai/delete_model', {
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({model: 'weeds'})}).then((r) => r.json())''')
    if 'running' not in str(answer.get('error')):
        problems.append(f'models: deleting the running model answered {answer}')
    shot(page, 'models')
    page.close()
    STATE.clear()
    STATE.update(before)


def check_last_class(browser, problems):
    """Turning the last class off means every class: ask first."""
    before = dict(STATE)
    STATE.update(algorithm='gog', current_model='weeds.pt', detect_classes=['ryegrass', 'Weed'],
                 model_classes={'0': 'weed', '1': 'crop'}, class_warning='Not in the model weeds: ryegrass. '
                 'Acting on: weed.')
    page = browser.new_page(viewport={'width': 1024, 'height': 600})
    page.goto(BASE_URL + '/')
    page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
    page.wait_for_function("document.getElementById('fieldNotices').textContent.includes('Check the classes')")
    page.click('#mainNav [data-view="settings"]')
    page.click('.ou-side [data-panel="ai"]')
    page.wait_for_selector('[data-cls="weed"].on')

    def sent():
        page.wait_for_timeout(900)
        calls = [c.kwargs.get('value') for c in FAKE['mqtt']._send_command.call_args_list
                 if c.args[:1] == ('set_detect_classes',)]
        FAKE['mqtt']._send_command.reset_mock()
        return calls

    sent()
    page.click('[data-cls="weed"]')
    page.wait_for_selector('.ou-modal')
    shot(page, 'last_class')
    if 'crop included' not in page.inner_text('.ou-modal'):
        problems.append('last class: the question does not say what happens')
    page.click('.ou-modal [data-a="no"]')
    if sent() != [] or not page.is_visible('[data-cls="weed"].on'):
        problems.append('last class: Go back changed the classes')
    page.click('[data-cls="weed"]')
    page.click('.ou-modal [data-a="yes"]')
    calls = sent()
    if calls != [[]]:
        problems.append(f'last class: Act on everything sent {calls}')
    page.reload()
    page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
    page.click('#mainNav [data-view="settings"]')
    page.click('.ou-side [data-panel="ai"]')
    page.wait_for_selector('[data-cls="weed"].on')
    page.click('[data-cls="crop"]')
    calls = sent()
    if page.query_selector('.ou-modal') or calls != [[]]:
        problems.append(f'turning a second class on asked, or sent {calls}')
    page.close()
    STATE.clear()
    STATE.update(before)


def check_start_answer(browser, problems):
    """Start and All outputs on say what the OWL did with the request, not
    that it was sent."""
    before = dict(STATE)
    for command in ('set_detection_enable', 'set_detection_mode'):
        getattr(FAKE['mqtt'], command).return_value = {'success': True, 'message': 'sent'}
    refused = {'request': 'off', 'effective': 'off', 'reason': 'firstboot', 'reason_text': 'Setup not finished'}
    notice = 'Finish setup in the OWL app to use detection.'
    STATE.update(detection_enable=False, detection_mode=1, offset_configured=True, spray=refused)
    page = browser.new_page(viewport={'width': 1280, 'height': 800})
    page.add_init_script("window.__toasts = [];")
    page.goto(BASE_URL + '/')
    page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
    page.evaluate("""() => { const real = window.showNotification;
        window.showNotification = function (...a) { window.__toasts.push(a); return real.apply(this, a); }; }""")

    def press(call):
        page.evaluate('() => { window.__toasts = []; }')
        page.evaluate('() => ' + call)
        return page.evaluate('() => window.__toasts')

    if notice not in page.inner_text('#fieldNotices'):
        problems.append('start: the Dashboard does not say setup has to be finished')
    for call in ('startDetection()', 'startAllNozzles()'):
        toasts = press(call)
        if any(t[2] == 'success' for t in toasts) or toasts[-1][1:3] != [notice, 'warning']:
            problems.append(f'start: {call} refused by the OWL showed {toasts}')
    shot(page, 'start_refused')

    STATE.update(spray={'request': 'spot', 'effective': 'spot', 'reason': None, 'reason_text': ''})
    toasts = press('startDetection()')
    if toasts[-1][1:3] != ['Detection started', 'success']:
        problems.append(f'start: accepted by the OWL showed {toasts}')
    page.close()
    STATE.clear()
    STATE.update(before)


def check_map_only(browser, problems):
    """The Map tab's button, and what every screen says while it is on,
    after the spray switch ended it, and when the OWL refused it."""
    before = dict(STATE)
    mqtt = FAKE['mqtt']
    off = {'request': 'off', 'effective': 'off', 'reason': None, 'reason_text': ''}
    STATE.update(detection_enable=False, detection_mode=1, offset_configured=True, spray=off,
                 image_sample_enable=False, mapping={'on': False})
    presses = []

    def answer(on):
        presses.append(on)
        if on:
            STATE.update(spray=dict(off, request='map', effective='map'), fault=None,
                         mapping={'on': True, 'recording': True, 'position': True, 'placed': 1204,
                                  'no_position': 0, 'capped': False, 'error': None})
        else:
            STATE.update(spray=off, mapping={'on': False})
        return {'success': True}
    mqtt.set_map_only.side_effect = answer

    for width, height, name in (*VIEWPORTS, (390, 844, 'phone')):
        page = browser.new_page(viewport={'width': width, 'height': height})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))

        def expect(text, where, sel):
            try:
                page.wait_for_function('([s, t]) => document.querySelector(s).textContent.includes(t)',
                                       arg=[sel, text], timeout=6000)
            except Exception:
                problems.append(f'{name}: {where} does not say {text!r}: {page.inner_text(sel)!r}')

        page.goto(BASE_URL + '/')
        page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
        page.click('#mainNav [data-view="map"]')
        shot(page, f'map_off_{name}')
        check_screen(page, f'{name} map', problems, kiosk=width > 800)
        presses.clear()
        page.click('#mapOnlySwitch')
        expect('Mapping, outputs off', 'the button', '#mapOnlyHint')
        expect('Map only', 'the top bar', '#stateText')
        if presses != [True]:
            problems.append(f'{name}: Map only sent {presses}')
        shot(page, f'map_on_{name}')
        check_screen(page, f'{name} map on', problems, kiosk=width > 800)
        page.click('#mainNav [data-view="field"]')
        expect('Map only is on. Outputs are off.', 'the Dashboard', '#fieldNotices')
        STATE['owl_running'] = False            # it went quiet: nothing is known about its outputs
        expect('Stopped', 'the top bar', '#stateText')
        for sel in ('#fieldNotices', '#sprayHint', '#mapNotices', '#mapOnlyHint'):
            if 'utputs off' in page.text_content(sel) or 'Map only is on' in page.text_content(sel):
                problems.append(f'{name}: {sel} says Map only is on while the OWL is stopped')
        STATE['owl_running'] = True
        expect('Map only is on. Outputs are off.', 'the Dashboard', '#fieldNotices')

        # The service runs but the state is old: the words go, what a tap sends stays
        old = {k: STATE[k] for k in ('spray', 'mapping', 'detection_mode')}
        for mode in (1, 2):
            STATE.update(state_age_s=9.0, detection_mode=mode)
            if mode == 2:
                STATE.update(spray=dict(off, request='blanket', effective='blanket'))
            expect('OWL not responding', 'the Dashboard', '#fieldNotices')
            expect('Not responding', 'the top bar', '#stateText')
            expect('OWL not responding', 'All outputs on', '#blanketHint')
            page.wait_for_function('(on) => document.getElementById("nozzleSwitch").getAttribute("aria-pressed") === on',
                                   arg='true' if mode == 2 else 'false')
            said = ' '.join(page.text_content(s) for s in (
                '#fieldNotices', '#stateText', '#sprayHint', '#blanketHint', '#mapOnlyHint', '#mapNotices', '#fieldStats'))
            for claim in ('utputs off', 'utputs are', 'All outputs on', 'Every output', 'Map only', 'Healthy'):
                if claim in said:
                    problems.append(f'{name}: says {claim!r} for an OWL that is not responding: {said!r}')
            shot(page, f'not_responding_{mode}_{name}')
            check_screen(page, f'{name} not responding', problems, kiosk=width > 800)
        STATE.update(old, state_age_s=1.2)
        expect('Map only is on. Outputs are off.', 'the Dashboard', '#fieldNotices')
        if page.get_attribute('#detectSwitch', 'aria-pressed') != 'false':
            problems.append(f'{name}: Detection shows on during Map only')

        STATE['mapping'] = dict(STATE['mapping'], position=False, no_position=9)
        expect('No GPS position. Nothing is mapped.', 'the Dashboard', '#fieldNotices')
        STATE['fault'] = {'code': 'camera_lost', 'message': 'No frame from camera', 'action': 'blanket'}
        expect('No frame from camera. All outputs are off.', 'the Dashboard', '#fieldNotices')
        if 'All outputs on' in page.inner_text('#fieldNotices'):
            problems.append(f'{name}: a fault says outputs are on during Map only')
        STATE['fault'] = None

        page.click('#mainNav [data-view="settings"]')
        page.click('.ou-side [data-panel="nozzles"]')
        expect('Map only is on.', 'Test outputs', '#nozzleTest')
        if page.query_selector('#nozzleTest [data-nz]:not([disabled])'):
            problems.append(f'{name}: outputs can be tested during Map only')
        shot(page, f'map_test_outputs_{name}')
        page.click('#nozzleTest [data-act="stop"]')
        page.wait_for_timeout(500)
        if presses != [True, False]:
            problems.append(f'{name}: Turn Map only off sent {presses}')

        # The spray switch: on ends it, and while on it cannot be started
        page.reload()
        page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
        STATE.update(detection_enable=True, detection_mode=0, spray=dict(
            off, request='spot', effective='spot', map_ended_by_switch=True))
        expect('Map only ended: cab switch on.', 'the Dashboard', '#fieldNotices')
        shot(page, f'map_ended_{name}')
        STATE.update(spray=dict(STATE['spray'], map_ended_by_switch=False, refusal={
            'request': 'map', 'reason': 'switch_on', 'reason_text': 'Turn the cab switch off first'}))
        mqtt.set_map_only.side_effect = lambda on: {'success': True}
        page.click('#mainNav [data-view="map"]')
        page.click('#mapOnlySwitch')
        expect('Map only did not start. Turn the cab switch off first.', 'the Map tab', '#mapNotices')
        if page.get_attribute('#mapOnlySwitch', 'aria-pressed') != 'false':
            problems.append(f'{name}: a refused Map only shows as on')
        shot(page, f'map_refused_{name}')
        mqtt.set_map_only.side_effect = answer
        STATE.update(detection_enable=False, detection_mode=1, spray=off, mapping={'on': False})
        if errors:
            problems.append(f'{name}: map JS errors {errors[:2]}')
        page.close()
    STATE.clear()
    STATE.update(before)


def run_checks():
    from playwright.sync_api import sync_playwright
    serve(build_app())
    problems = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for width, height, name in VIEWPORTS:
            page = browser.new_page(viewport={'width': width, 'height': height})
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(BASE_URL + '/')
            page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
            page.wait_for_timeout(500)
            shot(page, f'field_{name}')
            check_screen(page, f'{name} field', problems)
            for sel in ('#detectSwitch', '#nozzleSwitch', '#recordSwitch', '#liveOpen', '#pipeline-mode-selector',
                        '#sensitivity-buttons', '#view-field [data-pstep="confidence"]',
                        '#view-field [data-pstep="crop_buffer_px"]', '#fieldStats', '#powerBtn', '#mainNav'):
                where = page.evaluate(INSIDE_JS, sel)
                if where != 'ok':
                    problems.append(f'{name}: {sel} {where}')
            if page.inner_text('#mainNav [data-view="field"]').strip() != 'Dashboard':
                problems.append(f'{name}: first tab is not labelled Dashboard')
            for text in ('Speed', '9.8 km/h', 'Frame rate'):
                if text not in page.inner_text('#fieldStats'):
                    problems.append(f'{name}: Dashboard stats missing {text!r}')

            # Nozzle distance never entered. No pop-up over a rig that is
            # spraying; once spraying is off it asks, with the value to set.
            if page.query_selector('#nozzleDistanceSheet'):
                problems.append(f'{name}: nozzle distance pop-up shown while spraying')
            STATE['detection_enable'] = False
            try:
                page.wait_for_selector('#nozzleDistanceSheet', timeout=6000)
                sheet = page.inner_text('#nozzleDistanceSheet')
                if '30 cm' not in sheet or 'Measure' not in sheet:
                    problems.append(f'{name}: nozzle distance pop-up does not say what is in use: {sheet!r}')
                shot(page, f'nozzle_distance_popup_{name}')
                check_screen(page, f'{name} nozzle distance pop-up', problems)
                FAKE['mqtt']._send_command.reset_mock()
                for _ in range(5):
                    page.click('#nozzleDistanceSheet button[aria-label="More"]')
                page.click('#nozzleDistanceSheet [data-a="yes"]')
                page.wait_for_timeout(500)
                sent = [(c.args, c.kwargs) for c in FAKE['mqtt']._send_command.call_args_list]
                want = (('set_config_section',), {'section': 'Actuation', 'params': {'offset_cm': '35'}})
                if want not in sent:
                    problems.append(f'{name}: nozzle distance pop-up Save sent {sent}')
                if page.query_selector('#nozzleDistanceSheet'):
                    problems.append(f'{name}: nozzle distance pop-up stayed open after Save')
                # Later closes it for this page load; a reload asks again
                page.reload()
                page.wait_for_selector('#nozzleDistanceSheet', timeout=6000)
                page.click('#nozzleDistanceSheet [data-a="no"]')
                page.wait_for_timeout(2500)
                if page.query_selector('#nozzleDistanceSheet'):
                    problems.append(f'{name}: nozzle distance pop-up came back after Later')
            except Exception as e:
                problems.append(f'{name}: nozzle distance pop-up: {e}')
            finally:
                STATE['detection_enable'] = True
            page.wait_for_timeout(1200)

            # Still said on the Dashboard, and the link opens the setting
            if 'Output distance not set' not in page.inner_text('#fieldNotices'):
                problems.append(f'{name}: Dashboard does not warn that the nozzle distance is unset')
            page.click('#fieldNotices [data-act="offset"]')
            page.wait_for_timeout(300)
            if not page.is_visible('#nozzleOffset'):
                problems.append(f'{name}: "Set it" did not open the nozzle distance setting')
            elif '30' not in page.inner_text('#nozzleOffset .v'):
                problems.append(f'{name}: nozzle distance does not show the 30 cm in use')
            else:
                FAKE['mqtt']._send_command.reset_mock()
                page.click('#nozzleOffset button[aria-label="More"]')
                page.wait_for_timeout(900)
                sent = [(c.args, c.kwargs) for c in FAKE['mqtt']._send_command.call_args_list]
                want = (('set_config_section',), {'section': 'Actuation', 'params': {'offset_cm': '31'}})
                if want not in sent:
                    problems.append(f'{name}: nozzle distance + sent {sent}')
            if 'Output distance not set' not in page.inner_text('#offsetNotice'):
                problems.append(f'{name}: Test nozzles panel does not warn that the distance is unset')
            page.evaluate("document.getElementById('nozzleOffset').scrollIntoView({block: 'center'})")
            shot(page, f'settings_nozzle_distance_{name}')
            page.click('#mainNav [data-view="field"]')
            page.wait_for_timeout(200)

            # Live view pop-up: the stream only runs while it is open
            if page.get_attribute('#stream-img', 'src'):
                problems.append(f'{name}: camera stream runs with the pop-up closed')
            page.click('#liveOpen')
            page.wait_for_timeout(500)
            if not page.is_visible('#livePop') or not page.get_attribute('#stream-img', 'src'):
                problems.append(f'{name}: live view pop-up did not open the stream')
            shot(page, f'live_{name}')
            check_screen(page, f'{name} live view', problems)
            page.click('#livePop [data-close]')
            page.wait_for_timeout(200)
            if page.is_visible('#livePop') or page.get_attribute('#stream-img', 'src'):
                problems.append(f'{name}: live view pop-up did not close and stop the stream')
            if '214 photos' not in page.inner_text('#recordSwitch'):
                problems.append(f'{name}: recording hint missing the photo count')
            if 'Wheat' not in page.inner_text('#sessionChips') and 'wheat' not in page.inner_text('#sessionChips').lower():
                problems.append(f'{name}: recording chips missing')

            # AI on a unit without AI: stays on Colour, notice explains
            page.click('#pipeline-mode-selector [data-mode="gog"]')
            page.wait_for_timeout(200)
            if "isn't installed" not in page.inner_text('#detectNotice'):
                problems.append(f'{name}: no AI notice after tapping AI')
            if 'active' not in (page.get_attribute('#pipeline-mode-selector [data-mode="gob"]', 'class') or ''):
                problems.append(f'{name}: Colour lost its selection')
            shot(page, f'field_ai_blocked_{name}')
            check_screen(page, f'{name} field with notice', problems)

            # Data
            page.click('#mainNav [data-view="data"]')
            page.wait_for_selector('.ou-sess', timeout=5000)
            shot(page, f'data_{name}')
            check_screen(page, f'{name} data', problems)

            # Settings panels
            page.click('#mainNav [data-view="settings"]')
            for panel in PANELS:
                page.click(f'.ou-side [data-panel="{panel}"]')
                page.wait_for_timeout(250)
                shot(page, f'settings_{panel}_{name}')
                check_screen(page, f'{name} settings {panel}', problems)
            page.click('.ou-side [data-panel="ai"]')
            ai_text = page.inner_text('#panel-ai')
            if "AI isn't installed" not in ai_text or 'Install AI' not in ai_text:
                problems.append(f'{name}: AI models page does not offer Install AI')
            if 'Turn Track weeds on' not in ai_text:
                problems.append(f'{name}: tracking settings not explained while tracking is off')

            # Camera: every size from 320x240 up to the full picture
            page.click('.ou-side [data-panel="camera"]')
            sizes = page.eval_on_selector_all('#camRes button', 'bs => bs.map((b) => b.dataset.value)')
            if sizes[:1] != ['320x240'] or sizes[-1:] != ['1456x1088'] or len(sizes) < 8:
                problems.append(f'{name}: camera sizes {sizes}')

            # Test nozzles: greyed while spraying; once off, holding 2 tests it
            page.click('.ou-side [data-panel="nozzles"]')
            page.wait_for_timeout(300)
            if page.locator('#nozzleTest [data-nz]').count() != 8:
                problems.append(f'{name}: nozzle test does not show 8 nozzles')
            if not page.is_disabled('#nozzleTest [data-nz="0"]'):
                problems.append(f'{name}: nozzle buttons usable while spraying')
            STATE['detection_enable'] = False
            page.wait_for_timeout(2600)
            FAKE['mqtt']._send_command.reset_mock()
            page.hover('#nozzleTest [data-nz="1"]')
            page.mouse.down()
            page.wait_for_timeout(300)
            page.mouse.up()
            page.wait_for_timeout(400)
            calls = [(c.args, c.kwargs) for c in FAKE['mqtt']._send_command.call_args_list]
            if (('test_nozzles',), {'value': {'relays': [1], 'duration_ms': 10000}}) not in calls \
                    or (('test_nozzles',), {'value': {'relays': [], 'duration_ms': 0}}) not in calls:
                problems.append(f'{name}: holding nozzle 2 sent {calls[:4]}')
            STATE['detection_enable'] = True

            # Record modal opens from Field when recording is off
            STATE['image_sample_enable'] = False
            page.click('#mainNav [data-view="field"]')
            page.wait_for_timeout(2300)
            page.click('#recordSwitch')
            page.wait_for_selector('#record-modal:not([hidden])', timeout=3000)
            shot(page, f'record_modal_{name}')
            check_screen(page, f'{name} record modal', problems)
            page.click('#modal-cancel')
            STATE['image_sample_enable'] = True

            if errors:
                problems.append(f'{name}: JS errors {errors}')
            page.close()

        # Phone width: one column, bottom tabs
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.goto(BASE_URL + '/')
        page.wait_for_function("document.getElementById('stateText').textContent !== 'Connecting'")
        page.wait_for_timeout(400)
        shot(page, 'field_narrow')
        check_screen(page, 'narrow field', problems, kiosk=False)
        nav_box = page.locator('#mainNav').bounding_box()
        if not nav_box or nav_box['y'] + nav_box['height'] < 800:
            problems.append(f'narrow: tabs not at the bottom {nav_box}')
        page.click('#mainNav [data-view="settings"]')
        page.wait_for_timeout(200)
        shot(page, 'settings_narrow')
        check_screen(page, 'narrow settings list', problems, kiosk=False)
        page.click('.ou-side [data-panel="collection"]')
        page.wait_for_timeout(300)
        shot(page, 'settings_collection_narrow')
        check_screen(page, 'narrow data collection', problems, kiosk=False)
        if not page.is_visible('#panel-collection .ou-back'):
            problems.append('narrow: panel has no Back link')
        page.click('#panel-collection .ou-back')
        if not page.is_visible('.ou-side'):
            problems.append('narrow: Back does not return to the list')
        if errors:
            problems.append(f'narrow: JS errors {errors}')
        check_models(browser, problems)
        check_last_class(browser, problems)
        check_start_answer(browser, problems)
        check_map_only(browser, problems)
        from utils.paths import home_dir
        add_map_runs(home_dir('maps') / 'runs')
        check_maps(browser, BASE_URL + '/', 'standalone', (*VIEWPORTS, (390, 844, 'phone')), problems, shot, rig=False)
        browser.close()

    shutil.rmtree(TMP, ignore_errors=True)
    if problems:
        print('FAIL')
        for p_ in problems:
            print(' -', p_)
        return 1
    print('PASS: standalone redesign at 1024x600, 1280x720, 1280x800 and 390x844')
    return 0


if __name__ == '__main__':
    sys.exit(run_checks())
