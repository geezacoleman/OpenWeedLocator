"""Shared helpers for the redesign browser checks (standalone + networked).

CHECK_JS: page scroll size, visible buttons under 44 px, and any ' · '
joining items in the visible text. INSIDE_JS: is an element fully on
screen. fake_frame_jpeg(): a field-looking picture for screenshots.
check_maps(): the Map tab with maps on it, the same on both dashboards.
Not a test module (no test_ prefix).
"""

import sys
from pathlib import Path

# Every visible button / link-button: >= 44 px; text without ' · '
CHECK_JS = """
() => {
  const out = {small: [], dots: [], scroll: null};
  const de = document.scrollingElement;
  out.scroll = {h: de.scrollHeight, w: de.scrollWidth, ih: innerHeight, iw: innerWidth};
  const visible = (el) => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && el.offsetParent !== null; };
  document.querySelectorAll('button, a.ou-btn, a.ou-row, select, .ou-cls, .ou-lab.add, .leaflet-bar a').forEach((b) => {
    if (!visible(b)) return;
    if (b.closest('.notification-panel, .agent-panel, .config-sections, .numpad-overlay, .kb-overlay')) return;
    const r = b.getBoundingClientRect();
    if (r.height < 44 || r.width < 44) out.small.push((b.id || b.className || b.tagName) + ' ' + (b.textContent || '').trim().slice(0, 30) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
  });
  if (document.body.innerText.indexOf(' · ') !== -1) out.dots.push(document.body.innerText.split('\\n').filter((l) => l.indexOf(' · ') !== -1).slice(0, 5));
  return out;
}
"""

INSIDE_JS = """
(sel) => { const el = document.querySelector(sel); if (!el) return 'missing';
  const r = el.getBoundingClientRect();
  return (r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight + 0.5 && r.right <= innerWidth + 0.5) ? 'ok'
         : `outside ${Math.round(r.left)},${Math.round(r.top)},${Math.round(r.right)},${Math.round(r.bottom)}`; }
"""



def fake_frame_jpeg(width=728, height=544):
    """Soil stripes with three green weeds, as JPEG bytes."""
    import cv2
    import numpy as np
    img = np.zeros((height, width, 3), np.uint8)
    for x in range(-height, width, 30):
        cv2.line(img, (x, height), (x + height // 5, 0), (56, 80, 107), 14)
        cv2.line(img, (x + 15, height), (x + 15 + height // 5, 0), (76, 106, 138), 14)
    for (cx, cy, r) in ((210, 330, 48), (470, 180, 30), (600, 420, 20)):
        cv2.ellipse(img, (cx, cy), (r + 12, r), 0, 0, 360, (65, 142, 62), -1)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    return buf.tobytes()


def add_map_runs(runs):
    """Two passes of one day, a second day, and rocks among the weeds."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'unit'))
    from map_runs import write_run
    weeds = [(n / 4, (n % 9 - 4) / 10) for n in range(40, 360)]
    write_run(runs, weeds=weeds, rocks=[(30, 0.2), (31, 0.1)], no_position=3)
    write_run(runs, owl='owl-2', east=6, weeds=weeds[::7], number=1)
    write_run(runs, weeds=weeds[::20], day='2026-12-20')


def check_maps(browser, url, label, sizes, problems, shot, rig):
    """The maps already made: the list, the picture, the class buttons, the
    file that is saved, a new name and the boom layout."""
    for width, height, name in sizes:
        page = browser.new_page(viewport={'width': width, 'height': height}, accept_downloads=True)
        page.route('**/*.tile.openstreetmap.org/**', lambda route: route.abort())     # no internet
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))

        def say(text):
            problems.append(f'{label} {name} maps: {text}')

        def expect(sel, text):
            try:
                page.wait_for_function('([s, t]) => (document.querySelector(s) || {textContent: ""}).textContent.includes(t)',
                                       arg=[sel, text], timeout=8000)
            except Exception:
                say(f'{sel} does not say {text!r}: {page.text_content(sel)!r}')

        def type_in(sel, text):
            page.click(sel)                 # opens the on-screen keyboard
            page.keyboard.type(text)
            page.click('.numpad-ok')

        page.goto(url)
        page.click('#mainNav [data-view="map"]')
        expect('#mapList', '20 December')
        page.click('#mapList .om-item:not(:has-text("20 December"))')
        expect('.om-chips', 'rock')
        page.wait_for_timeout(700)
        shot(page, f'maps_density_{name}')
        # Something is painted: grey ground and a density colour
        painted = """() => { const seen = new Set(); document.querySelectorAll('.om-leaflet canvas').forEach((c) => {
            const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
            for (let i = 0; i < d.length; i += 4) if (d[i + 3] > 200) seen.add([d[i], d[i + 1], d[i + 2]].map((v) => v >> 4).join()); });
            return seen.size; }"""
        if page.evaluate(painted) < 2:
            say('no density squares drawn')
        res = page.evaluate(CHECK_JS)
        if res['small'] or res['dots']:
            say(f'small targets or dots {res}')
        if width > 800 and (res['scroll']['h'] > height + 1 or res['scroll']['w'] > width + 1):
            say(f'page scrolls {res["scroll"]}')
        page.click('.om-chip[data-cls="ryegrass"]')
        expect('.om-stats', 'On the map2')
        page.click('[data-mode="each"]')
        page.wait_for_timeout(700)
        shot(page, f'maps_each_{name}')
        page.click('.om-chip[data-cls="ryegrass"]')

        page.click('#mapCard [data-a="download"]')
        page.click('.om-format[data-format="pdf"]')
        type_in('.ou-modal [name="product"]', 'Product A')
        shot(page, f'maps_download_{name}')
        inside = page.evaluate(INSIDE_JS, '.ou-modal [data-a="yes"]')
        if width > 800 and inside != 'ok':
            say(f'the Download button is {inside}')
        with page.expect_download(timeout=60000) as saved:
            page.click('.ou-modal [data-a="yes"]')
        if not saved.value.suggested_filename.endswith('.pdf'):
            say(f'saved {saved.value.suggested_filename}')

        page.click('#mapCard [data-a="more"]')
        page.click('.ou-modal .ou-row:has-text("Rename map")')
        type_in('.ou-modal input', f' <b>{name}')
        page.click('.ou-modal [data-a="yes"]')
        expect('#mapList .om-item.on b', f'<b>{name}')

        page.click('#mainNav [data-view="settings"]')
        page.click('.ou-side [data-panel="boom"]')
        page.wait_for_selector('#boomLayout [data-a="save"]')
        shot(page, f'boom_{name}')
        if rig:
            first = page.inner_text('.om-owl b')
            page.click('.om-owl [data-move="1"]')
            if page.inner_text('.om-owl b') == first:
                say('the arrow did not move the OWL')
        page.click('#boomLayout [data-k="view"] button:last-child')
        page.click('#boomLayout [data-a="save"]')
        page.click('.ou-modal .ou-row:has-text("All maps")')
        page.wait_for_selector('.ou-modal', state='detached')
        page.click('#mainNav [data-view="map"]')
        expect('.om-stats', 'ha')
        if errors:
            say(f'JS errors {errors}')
        page.close()
