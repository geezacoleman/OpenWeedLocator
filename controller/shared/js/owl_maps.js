/* ==========================================================================
   Maps: the Map tab's list and map, downloads, field outlines and the boom
   layout. The same on the standalone dashboard and the networked controller;
   everything comes from /api/maps (utils/map_routes.py).
   ========================================================================== */
window.OwlMaps = (function () {
    'use strict';

    const U = () => window.OwlUI;
    const esc = (s) => U().esc(s);
    const LIST_MS = 10000;
    const LIVE_MS = 4000;
    const SLOW_MS = 30000;       // how long a slow answer is waited for before asking again
    const M_PER_DEG = 111320;
    const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
        'October', 'November', 'December'];
    const FORMATS = {
        shp: ['Shapefile', 'For farm software'],
        geojson: ['GeoJSON', 'For GIS'],
        pdf: ['PDF report', 'To print or send'],
        kmz: ['KMZ', 'For Google Earth'],
        csv: ['CSV', 'For spreadsheets'],
    };
    const LAYERS = { cells: 'Density', points: 'Individuals', patches: 'Patches', track: 'Track' };

    let el = null;               // {list, panel, notices}
    let opts = {};
    let info = null;             // the last /api/maps answer
    let boom = null;             // the last /api/maps/boom answer
    let chosen = null;           // id of the map on screen
    let picked = false;          // someone chose it, so a new run does not take its place
    let off = {};                // map id -> {class: true} switched off
    let mode = 'density';
    let drawn = {};              // what is on the map: {id, key, version, cells, points}
    let map = null;
    let layer = null;
    let outline = null;
    let trailLine = null;
    let marker = null;
    let place = null;            // the last position
    let follow = true;
    let timers = [];
    let notWeeds = null;         // classes left out of the weed count; null until read
    let notWeedsAsked = 0;
    let asked = 0;               // the newest request for a layer: older answers are dropped
    let waiting = null;          // {key, at} of that request while its answer is on the way

    // ---------- asking ----------
    async function api(url, options, guarded) {
        const res = await (guarded ? U().guardedFetch(url, options) : fetch(url, options));
        const body = await res.json().catch(() => ({}));
        if (!res.ok || body.success === false) {
            const error = new Error(body.error || 'Failed. Try again');
            error.status = res.status;
            throw error;
        }
        return body;
    }

    function send(url, method, body, guarded) {
        return api(url, { method: method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }, guarded);
    }

    const failed = (e) => U().toast(e.message, 'error');

    // ---------- words ----------
    function day(date, short) {
        const [y, m, d] = date.split('-').map(Number);
        const now = new Date();
        if (short && now.getFullYear() === y && now.getMonth() + 1 === m && now.getDate() === d) return 'Today';
        return d + ' ' + MONTHS[m - 1] + (short && now.getFullYear() === y ? '' : ' ' + y);
    }
    const area = (ha) => (ha < 10 ? ha.toFixed(2) : ha.toFixed(1)) + ' ha';
    const size = (m) => (m.area_ha === null ? m.distance_km.toFixed(1) + ' km' : area(m.area_ha));
    const clock = (iso) => (iso ? new Date(iso).toTimeString().slice(0, 5) : '');
    const current = () => (info ? info.maps.find((m) => m.id === chosen) : null) || null;
    const shown = (m) => m.classes.filter((c) => !(off[m.id] || {})[c.name]);

    function colour(m, name) {
        const n = m.classes.findIndex((c) => c.name === name);
        return info.class_colours[Math.max(0, n) % info.class_colours.length];
    }

    // ---------- the map itself ----------
    const world = (lat, lon) => {        // Web Mercator, the whole world 1 wide
        const s = Math.sin(lat * Math.PI / 180);
        return [(lon + 180) / 360, 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)];
    };

    function placer(origin) {
        const east = M_PER_DEG * Math.cos(origin[0] * Math.PI / 180);
        return (x, y) => world(origin[0] + y / M_PER_DEG, origin[1] + x / east);
    }

    // Squares and single weeds are drawn on canvas tiles: thousands of them
    // stay smooth while the map is moved.
    function tileLayer() {
        const Tiles = L.GridLayer.extend({
            createTile: function (at) {
                const tile = document.createElement('canvas');
                const px = this.getTileSize().x;
                const ratio = Math.min(2, window.devicePixelRatio || 1);
                tile.width = tile.height = px * ratio;
                const ctx = tile.getContext('2d');
                ctx.scale(ratio, ratio);
                drawTile(ctx, px, at.x, at.y, px * Math.pow(2, at.z));
                return tile;
            },
        });
        return new Tiles({ maxZoom: 22, zIndex: 10, updateWhenZooming: false });
    }

    function drawTile(ctx, px, tx, ty, scale) {
        const left = tx * px;
        const top = ty * px;
        const c = drawn.squares;
        if (c) {
            for (let i = 0; i < c.fill.length; i += 1) {
                const x0 = c.at[4 * i] * scale - left;
                const y0 = c.at[4 * i + 1] * scale - top;
                const x1 = c.at[4 * i + 2] * scale - left;
                const y1 = c.at[4 * i + 3] * scale - top;
                if (x1 < 0 || y1 < 0 || x0 > px || y0 > px) continue;
                const found = c.fill[i] && mode === 'density';
                ctx.globalAlpha = found ? 0.9 : 0.75;
                ctx.fillStyle = found ? c.fill[i] : info.density.none;
                ctx.fillRect(x0, y0, Math.max(1, x1 - x0) + 0.4, Math.max(1, y1 - y0) + 0.4);
            }
        }
        ctx.globalAlpha = 1;
        const p = drawn.dots;
        if (p && mode === 'each') {
            const r = Math.max(3.5, Math.min(9, scale / 40075016 * 0.6));
            ctx.lineWidth = 1.2;
            ctx.strokeStyle = '#fff';
            for (let i = 0; i < p.fill.length; i += 1) {
                const x = p.at[2 * i] * scale - left;
                const y = p.at[2 * i + 1] * scale - top;
                if (x < -r - 1 || y < -r - 1 || x > px + r + 1 || y > px + r + 1) continue;
                ctx.beginPath();
                ctx.arc(x, y, r, 0, 2 * Math.PI);
                ctx.fillStyle = p.fill[i];
                ctx.fill();
                if (r > 4) ctx.stroke();
            }
        }
    }

    function step(density) {
        if (density <= 0) return null;
        const steps = info.density.steps;
        return info.density.colours[steps.filter((s) => density >= s).length];
    }

    function squares(answer) {
        const at = new Float64Array(answer.cells.length * 4);
        const where = placer(answer.origin);
        const s = answer.size;
        const fill = answer.cells.map((c, i) => {
            const a = where(c[0] * s, (c[1] + 1) * s);
            const b = where((c[0] + 1) * s, c[1] * s);
            at.set([a[0], a[1], b[0], b[1]], 4 * i);
            return step(c[2]);
        });
        return { at: at, fill: fill };
    }

    function dots(answer, m) {
        const at = new Float64Array(answer.points.length * 2);
        const where = placer(answer.origin);
        const colours = answer.classes.map((name) => colour(m, name));
        const fill = answer.points.map((p, i) => {
            at.set(where(p[0], p[1]), 2 * i);
            return colours[p[2]];
        });
        return { at: at, fill: fill, rows: answer.points, classes: answer.classes, total: answer.total };
    }

    function start() {
        if (map || typeof L === 'undefined') return;
        map = L.map(el.panel.querySelector('.om-leaflet'), {
            fadeAnimation: false,           // the squares would flash each time a live map grows
            zoomControl: false, center: [-25, 134], zoom: 3, maxZoom: 22, preferCanvas: true,
        });
        L.control.zoom({ position: 'topright' }).addTo(map);
        // Streets only where there is internet; the squares need none
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
            maxZoom: 22, maxNativeZoom: 19, opacity: 0.4, attribution: '&copy; OpenStreetMap contributors', crossOrigin: true,
        }).addTo(map);
        layer = tileLayer().addTo(map);
        trailLine = L.polyline([], { color: '#336AA3', weight: 2, opacity: 0.7 }).addTo(map);
        const Buttons = L.Control.extend({
            options: { position: 'topright' },
            onAdd: function () {
                const box = L.DomUtil.create('div', 'om-ctl');
                box.innerHTML = '<button type="button" data-go="here">Centre</button><button type="button" data-go="all">Show all</button>';
                L.DomEvent.disableClickPropagation(box);
                box.addEventListener('click', (e) => {
                    if (e.target.dataset.go === 'all') { follow = false; fit(); }
                    if (e.target.dataset.go === 'here') {
                        if (!place) { U().toast('No GPS position', 'info'); return; }
                        follow = true;
                        map.setView([place.latitude, place.longitude], Math.max(map.getZoom(), 18));
                    }
                });
                return box;
            },
        });
        map.addControl(new Buttons());
        map.on('dragstart', () => { follow = false; });
        map.on('moveend', () => {        // more of them than one answer holds
            if (mode === 'each' && drawn.dots && drawn.dots.total > drawn.dots.rows.length) loadDots();
        });
        map.on('click', tell);
        if (place) position(place);
    }

    function fit() {
        const m = current();
        if (map && m && m.box) map.fitBounds([[m.box[0], m.box[1]], [m.box[2], m.box[3]]], { padding: [24, 24], maxZoom: 20, animate: false });
    }

    // Tapping a weed says what it is and where
    function tell(e) {
        const p = drawn.dots;
        if (mode !== 'each' || !p) return;
        const scale = 256 * Math.pow(2, map.getZoom());
        const [x, y] = world(e.latlng.lat, e.latlng.lng);
        let best = -1;
        let near = 22;
        for (let i = 0; i < p.fill.length; i += 1) {
            const d = Math.hypot(p.at[2 * i] - x, p.at[2 * i + 1] - y) * scale;
            if (d < near) { near = d; best = i; }
        }
        if (best < 0) return;
        const row = p.rows[best];
        const lat = p.origin[0] + row[1] / M_PER_DEG;
        const lon = p.origin[1] + row[0] / (M_PER_DEG * Math.cos(p.origin[0] * Math.PI / 180));
        L.popup({ closeButton: false }).setLatLng([lat, lon]).setContent('<b>' + esc(p.classes[row[2]]) + '</b><br>' +
            (row[3] === null ? '' : 'Confidence ' + Math.round(row[3] * 100) + '%<br>') + lat.toFixed(6) + ', ' + lon.toFixed(6)).openOn(map);
    }

    // ---------- loading ----------
    async function loadList() {
        try {
            info = await api('/api/maps');
            notWeeds = info.not_weeds;
        } catch (e) {
            if (!info) el.list.innerHTML = '<p class="ou-hint">' + esc(e.status === 404 ? 'Update OWL to use maps' : 'Maps not loaded') + '</p>';
            return;
        }
        if (!boom) loadBoom();
        const live = info.maps.find((m) => m.live);
        if (!current() || (live && !picked)) choose((live || info.maps[0] || {}).id || null);
        else { renderList(); renderPanel(); loadLayer(); }
    }

    async function loadBoom() {
        try { boom = await api('/api/maps/boom'); renderNotices(); } catch (e) { /* the map works without */ }
    }

    function choose(id, byHand) {
        if (byHand) picked = !(info.maps.find((m) => m.id === id) || {}).live;
        if (id !== chosen) {
            chosen = id;
            drawn = {};
            follow = true;
            if (outline) { outline.remove(); outline = null; }
            if (layer) layer.redraw();
            fit();
            if (current() && current().field) loadOutline();
        }
        renderList();
        renderPanel();
        loadLayer();
    }

    function classQuery(m) {
        const on = shown(m);
        if (on.length === m.classes.length) return '';
        return on.length ? on.map((c) => '&class=' + encodeURIComponent(c.name)).join('') : '&classes=';
    }

    async function loadLayer() {
        const m = current();
        if (!m || !map) return;
        const key = m.id + classQuery(m);
        const known = drawn.key === key ? drawn.version : '';
        if (known === m.version && !m.live) { if (mode === 'each' && !drawn.dots) loadDots(); return; }
        if (waiting && waiting.key === key && Date.now() - waiting.at < SLOW_MS) return;
        const mine = ++asked;
        waiting = { key: key, at: Date.now() };
        try {
            const answer = await api('/api/maps/' + m.id + '/features?layer=cells' + classQuery(m) + (known ? '&since=' + known : ''));
            if (mine !== asked || chosen !== m.id) return;
            if (answer.unchanged) { if (mode === 'each' && !drawn.dots) loadDots(); return; }
            const first = !drawn.key;
            drawn = { key: key, version: answer.version, squares: squares(answer), dots: drawn.key === key ? drawn.dots : null };
            layer.redraw();
            if (first) fit();
            if (mode === 'each') loadDots();
        } catch (e) { if (e.status === 404) loadList(); } finally { if (mine === asked) waiting = null; }
    }

    async function loadDots() {
        const m = current();
        if (!m) return;
        const key = drawn.key;
        let box = '';
        if (drawn.dots && drawn.dots.total > drawn.dots.rows.length) {
            const b = map.getBounds();
            box = '&bbox=' + [b.getSouth(), b.getWest(), b.getNorth(), b.getEast()].map((v) => v.toFixed(6)).join(',');
        }
        try {
            const answer = await api('/api/maps/' + m.id + '/features?layer=points' + classQuery(m) + box);
            if (drawn.key !== key) return;
            const total = box ? Math.max(drawn.dots.total, answer.total) : answer.total;
            drawn.dots = Object.assign(dots(answer, m), { origin: answer.origin, total: total, hidden: answer.total - answer.points.length });
            layer.redraw();
            renderFoot();
        } catch (e) { /* the next look asks again */ }
    }

    async function loadOutline() {
        const id = chosen;
        try {
            const answer = await api('/api/maps/' + id + '/features?layer=field');
            if (id !== chosen || !answer.rings || !map) return;
            outline = L.polyline(answer.rings.map((ring) => ring.map((p) => [p[1], p[0]])), { color: '#3A4855', weight: 2.5 }).addTo(map);
        } catch (e) { /* drawn without it */ }
    }

    // ---------- the list ----------
    function renderList() {
        const html = info.maps.length ? info.maps.map((m) => '<button type="button" class="om-item' + (m.id === chosen ? ' on' : '') + '" data-map="' + esc(m.id) +
            '" aria-pressed="' + (m.id === chosen) + '"><span class="main"><b>' + esc(m.name) + '</b><span>' + esc(day(m.date, true) + ', ' + size(m)) + '</span></span>' +
            (m.live ? '<span class="ou-pill ok"><span class="ou-dot"></span>Live</span>' : '') + '</button>').join('')
            : '<p class="ou-hint">No maps yet. Turn on Detection or Map only.</p>';
        if (el.list.dataset.html === html) return;
        el.list.dataset.html = html;
        el.list.innerHTML = html;
        el.list.querySelectorAll('[data-map]').forEach((b) => b.addEventListener('click', () => choose(b.dataset.map, true)));
    }

    function renderNotices() {
        if (!info) return;
        const out = [];
        const m = current();
        const store = info.storage;
        if (store.full) out.push(U().notice('bad', '<b>Storage full, maps not saving.</b> Delete recordings or maps.'));
        else if (store.low) out.push(U().notice('warn', '<b>Under 1 GB free.</b> Delete recordings or maps.'));
        const layoutLink = ' <button type="button" class="lnk" data-act="boom">Open ' + (boom && boom.rig ? 'Boom layout' : 'Map setup') + ' ›</button>';
        if (m) {
            const lost = m.owls.filter((o) => !o.placed).map((o) => o.id);
            if (lost.length && boom && boom.rig) {
                out.push(U().notice('warn', '<b>' + esc(lost.join(', ')) + ': boom position not set.</b>' + layoutLink));
            }
            const away = m.owls.filter((o) => !o.complete).map((o) => o.id);
            if (away.length && boom && boom.rig) {
                out.push(U().notice('info', '<b>' + esc(away.join(', ')) + ' offline.</b> ' +
                    (away.length > 1 ? 'Their detections are added when they reconnect.' : 'Its detections are added when it reconnects.')));
            }
            if (m.area_ha === null) out.push(U().notice('info', '<b>No area: camera view width not set.</b>' + layoutLink));
        }
        const html = out.join('');
        if (el.notices.dataset.html === html) return;
        el.notices.dataset.html = html;
        el.notices.innerHTML = html;
        el.notices.querySelectorAll('[data-act="boom"]').forEach((b) => b.addEventListener('click', () => opts.openBoom()));
    }

    // ---------- the map's own bar, legend and figures ----------
    function buildPanel() {
        el.panel.innerHTML =
            '<div class="om-bar"><div class="om-chips"></div><div class="om-tools">' +
            '<div class="ou-seg om-mode"><button type="button" data-mode="density" aria-pressed="true">Density</button><button type="button" data-mode="each" aria-pressed="false">Individuals</button></div>' +
            '<button type="button" class="ou-btn navy slim" data-a="download">' + U().ICONS.down + 'Download</button>' +
            '<button type="button" class="ou-btn ghost slim" data-a="more">More</button></div></div>' +
            '<div class="om-map"><div class="om-leaflet"></div><div class="om-gps" hidden></div>' +
            '<div class="om-foot"><span class="om-accuracy"></span><span class="om-legend"></span></div></div>' +
            '<div class="ou-stats flat om-stats"></div>';
        el.panel.querySelectorAll('[data-mode]').forEach((b) => b.addEventListener('click', () => {
            mode = b.dataset.mode;
            el.panel.querySelectorAll('[data-mode]').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
            if (map) map.closePopup();
            if (layer) layer.redraw();
            renderFoot();
            if (mode === 'each') loadDots();
        }));
        el.panel.querySelector('[data-a="download"]').addEventListener('click', downloadSheet);
        el.panel.querySelector('[data-a="more"]').addEventListener('click', moreSheet);
    }

    function renderPanel() {
        const m = current();
        el.panel.querySelectorAll('[data-a="download"], [data-mode]').forEach((b) => { b.disabled = !m; });
        const chips = !m ? '' : m.classes.map((c) => {
            const on = !(off[m.id] || {})[c.name];
            return '<button type="button" class="om-chip' + (on ? '' : ' off') + '" data-cls="' + esc(c.name) + '" aria-pressed="' + on + '"><i style="background:' +
                colour(m, c.name) + '"></i>' + esc(c.name) + '<span>' + (c.count + c.no_position).toLocaleString('en') + '</span></button>';
        }).join('');
        const box = el.panel.querySelector('.om-chips');
        if (box.dataset.html !== chips) {
            box.dataset.html = chips;
            box.innerHTML = chips;
            box.querySelectorAll('[data-cls]').forEach((b) => b.addEventListener('click', () => {
                const set = off[m.id] = off[m.id] || {};
                if (set[b.dataset.cls]) delete set[b.dataset.cls];
                else set[b.dataset.cls] = true;
                renderPanel();
                loadLayer();
            }));
            box.addEventListener('scroll', moreChips, { passive: true });
        }
        moreChips();
        renderFoot();
        renderFigures();
        renderNotices();
    }

    // Class buttons out of sight: the row fades out on that side
    function moreChips() {
        const box = el.panel.querySelector('.om-chips');
        box.classList.toggle('before', box.scrollLeft > 4);
        box.classList.toggle('after', box.scrollWidth - box.clientWidth - box.scrollLeft > 4);
    }

    function renderFoot() {
        if (!info) return;
        const legend = el.panel.querySelector('.om-legend');
        const m = current();
        legend.hidden = !m;
        const c = info.density;
        const swatch = (colourOf, label) => '<i style="background:' + colourOf + '"></i>' + (label ? esc(label) : '');
        legend.innerHTML = mode === 'density'
            ? swatch(c.none, 'None') + swatch(c.colours[0], 'Under ' + c.steps[0]) + c.steps.map((s, i) => swatch(c.colours[i + 1], s + '+')).join('') + ' per m²'
            : drawn.dots && drawn.dots.hidden > 0 ? 'Zoom in to see all ' + drawn.dots.total.toLocaleString('en') : swatch(c.none, 'Covered');
        el.panel.querySelector('.om-accuracy').textContent = m ? info.accuracy.text : '';
    }

    function renderFigures() {
        const m = current();
        const speed = place && typeof place.speed_kmh === 'number' ? place.speed_kmh.toFixed(1) + ' km/h' : null;
        const cells = [m && !m.live
            ? { label: 'Time', value: clock(m.started_at) + ' to ' + clock(m.ended_at), cls: 'opt' }
            : { label: 'Speed', value: speed }];
        // The same numbers as on the class buttons, so they add up
        const count = (weeds) => shown(m).filter((c) => (c.weed !== false) === weeds)
            .reduce((n, c) => n + c.count + c.no_position, 0).toLocaleString('en');
        const others = m ? m.classes.filter((c) => c.weed === false) : [];
        const ha = (v) => (typeof v === 'number' ? area(v) : null);
        cells.push({ label: 'Area mapped', value: m ? ha(m.area_ha) : null }, { label: 'Area driven', value: m ? ha(m.area_driven_ha) : null },
            { label: 'Weed count', value: m ? count(true) : null });
        if (others.length) cells.push({ label: others.length === 1 ? others[0].name : 'Other objects', value: count(false) });
        cells.push({ label: 'Outputs on', value: m && m.area_driven_ha ? Math.round(100 * m.outputs_on_ha / m.area_driven_ha) + '%' : null },
            { label: 'No GPS position', value: m ? shown(m).reduce((n, c) => n + c.no_position, 0).toLocaleString('en') : null });
        U().statCells(el.panel.querySelector('.om-stats'), cells);
    }

    // ---------- where the rig is ----------
    // p: {latitude, longitude, speed_kmh, satellites}, or null without a fix.
    // text: what the GPS is doing when there is none.
    function position(p, text) {
        place = p && typeof p.latitude === 'number' && typeof p.longitude === 'number' ? p : null;
        if (!el) return;
        const pill = el.panel.querySelector('.om-gps');
        pill.hidden = false;
        pill.className = 'om-gps' + (place ? ' ok' : '');
        pill.textContent = place ? 'GPS' + (place.satellites ? ', ' + place.satellites + ' satellites' : '') : (text || 'No GPS position');
        if (map) {
            if (!place) {
                if (marker) marker.setStyle({ opacity: 0.35, fillOpacity: 0.35 });
            } else {
                const at = [place.latitude, place.longitude], first = !marker;
                if (first) marker = L.circleMarker(at, { radius: 8, color: '#fff', weight: 2, fillColor: '#336AA3', fillOpacity: 1 }).addTo(map);
                marker.setLatLng(at).setStyle({ opacity: 1, fillOpacity: 1 });
                const m = current();
                if (follow && (!m || m.live) && ((first && !m) || !map.getBounds().pad(-0.15).contains(at))) {
                    map.setView(at, Math.max(map.getZoom(), m ? map.getZoom() : 18), { animate: false });
                }
            }
        }
        if (info) renderFigures();
    }

    // The way driven, when nothing is being mapped: [[lon, lat], ...]
    function trail(line) {
        const m = current();
        if (trailLine) trailLine.setLatLngs(m && !m.live ? [] : line.map((p) => [p[1], p[0]]));
    }

    // ---------- sheets ----------
    function sheet(html, onClose) {
        const scrim = document.createElement('div');
        scrim.className = 'ou-scrim';
        scrim.innerHTML = '<div class="ou-modal" role="dialog" aria-modal="true">' + html + '</div>';
        (document.querySelector('.ou-app') || document.body).appendChild(scrim);
        const close = () => { scrim.remove(); if (onClose) onClose(); };
        scrim.addEventListener('click', (e) => { if (e.target === scrim) close(); });
        return { el: scrim, close: close, find: (q) => scrim.querySelector(q), all: (q) => Array.from(scrim.querySelectorAll(q)) };
    }

    let format = 'shp';
    let include = ['cells', 'points'];
    function downloadSheet() {
        const m = current();
        if (!m) return;
        let gone = false;
        const s = sheet('<h3>Download map</h3><p>' + esc(m.name + ', ' + day(m.date)) + '</p><div class="ou-list om-formats">' +
            Object.keys(FORMATS).map((f) => '<button type="button" class="ou-row om-format" data-format="' + f + '"' + (info.formats.indexOf(f) < 0 ? ' disabled' : '') +
                '><span class="ou-radio"></span><span class="main"><span class="name">' + FORMATS[f][0] + '</span><span class="meta">' +
                (info.formats.indexOf(f) < 0 ? 'Update OWL first' : FORMATS[f][1]) + '</span></span></button>').join('') + '</div>' +
            '<div data-for="data"><span class="ou-label">Include</span><div class="om-include">' + Object.keys(LAYERS).map((k) =>
                '<button type="button" class="ou-cls" data-layer="' + k + '"><i></i>' + LAYERS[k] + '</button>').join('') + '</div></div>' +
            '<div class="om-pair" data-for="pdf"><label class="ou-label">Product (optional)<input class="ou-input" data-numpad data-label="Product" name="product" type="text" maxlength="200" autocomplete="off"></label>' +
            '<label class="ou-label">Rate (optional)<input class="ou-input" data-numpad data-label="Rate" name="rate" type="text" maxlength="100" autocomplete="off"></label></div>' +
            '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Cancel</button><button type="button" class="ou-btn navy" data-a="yes">Download</button></div>',
        () => { gone = true; });
        const go = s.find('[data-a="yes"]');
        const product = s.find('[name="product"]');
        const rate = s.find('[name="rate"]');
        product.value = m.product || '';
        rate.value = m.rate || '';
        if (info.formats.indexOf(format) < 0) format = info.formats[0];
        function paint() {
            s.all('[data-format]').forEach((b) => {
                b.querySelector('.ou-radio').classList.toggle('on', b.dataset.format === format);
                b.setAttribute('aria-pressed', String(b.dataset.format === format));
            });
            s.all('[data-layer]').forEach((b) => b.classList.toggle('on', include.indexOf(b.dataset.layer) >= 0));
            s.find('[data-for="data"]').hidden = format === 'pdf' || format === 'csv';
            s.find('[data-for="pdf"]').hidden = format !== 'pdf';
            go.disabled = !include.length && format !== 'pdf' && format !== 'csv';
        }
        s.all('[data-format]').forEach((b) => b.addEventListener('click', () => { format = b.dataset.format; paint(); }));
        s.all('[data-layer]').forEach((b) => b.addEventListener('click', () => {
            const k = b.dataset.layer;
            include = include.indexOf(k) >= 0 ? include.filter((x) => x !== k) : include.concat(k);
            paint();
        }));
        s.find('[data-a="no"]').addEventListener('click', s.close);
        go.addEventListener('click', async () => {
            go.disabled = true;
            go.textContent = 'Making file';
            try {
                if (format === 'pdf' && ((product.value.trim() || null) !== (m.product || null) || (rate.value.trim() || null) !== (m.rate || null))) {
                    await send('/api/maps/' + m.id, 'PATCH', { product: product.value, rate: rate.value });
                }
                const url = '/api/maps/' + m.id + '/export?format=' + format + '&layers=' + include.join(',') + classQuery(m) + '&prepare=1';
                let file = await api(url);
                while (!file.ready) {
                    if (gone) return;
                    file = await api(url);
                }
                if (gone) return;
                s.close();
                handOver(file);
                loadList();
            } catch (e) {
                failed(e);
                go.textContent = 'Download';
                paint();
            }
        });
        paint();
    }

    function save(file) {
        const a = document.createElement('a');
        a.href = file.url;
        a.download = file.filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
    }

    // On the controller's own screen the file belongs on a phone
    function handOver(file) {
        const here = ['localhost', '127.0.0.1', '[::1]'].indexOf(window.location.hostname) >= 0;
        if (!here || !file.phone || typeof qrcode === 'undefined') { save(file); return; }
        const qr = qrcode(0, 'L');
        qr.addData(file.phone);
        qr.make();
        const s = sheet('<h3>' + esc(file.filename) + '</h3><p>Scan with a phone on this network</p><div class="om-qr">' +
            qr.createSvgTag({ cellSize: 4, margin: 2, scalable: true }) + '</div><div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="save">Save to this device</button>' +
            '<button type="button" class="ou-btn navy" data-a="no">Done</button></div>');
        s.find('[data-a="no"]').addEventListener('click', s.close);
        s.find('[data-a="save"]').addEventListener('click', () => { save(file); s.close(); });
    }

    async function nameSheet(m) {
        const s = sheet('<h3>Rename map</h3><input class="ou-input" data-numpad data-label="Name" type="text" maxlength="80" autocomplete="off" aria-label="Name">' +
            '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Cancel</button><button type="button" class="ou-btn navy" data-a="yes">Save</button></div>');
        s.find('input').value = m.name;
        s.find('[data-a="no"]').addEventListener('click', s.close);
        s.find('[data-a="yes"]').addEventListener('click', () => {
            send('/api/maps/' + m.id, 'PATCH', { name: s.find('input').value }).then(() => { s.close(); loadList(); }).catch(failed);
        });
    }

    async function moreSheet() {
        const m = current();
        const same = m ? info.maps.filter((x) => x.id !== m.id && x.date === m.date) : [];
        const choices = m ? [{ label: 'Rename map', value: 'name' }] : [];
        if (same.length) choices.push({ label: 'Join maps', value: 'join' });
        if (m && m.runs > 1) choices.push({ label: 'Split map', value: 'split' });
        choices.push({ label: 'Field boundaries', value: 'fields' });
        if (m) choices.push({ label: 'Delete map', danger: true, value: 'delete' });
        const what = await U().choose({ title: m ? m.name : 'Maps', choices: choices });
        try {
            if (what === 'name') nameSheet(m);
            if (what === 'fields') fieldsSheet();
            if (what === 'join') {
                const other = await U().choose({ title: 'Join with which map?', choices: same.map((x) => ({
                    label: x.name, hint: clock(x.started_at) + ' to ' + clock(x.ended_at) + ', ' + size(x), value: x.id })) });
                if (!other) return;
                await send('/api/maps/join', 'POST', { maps: [m.id, other] });
                loadList();
            }
            if (what === 'split') {
                const runs = (await api('/api/maps/' + m.id)).map.run_list;
                const run = await U().choose({ title: 'Which run becomes its own map?', choices: runs.map((r) => ({
                    label: (r.owl || 'OWL') + ', ' + clock(r.started_at), hint: r.ended_at ? 'Until ' + clock(r.ended_at) : 'Not finished', value: r.id })) });
                if (!run) return;
                await send('/api/maps/' + m.id + '/split', 'POST', { runs: [run] });
                loadList();
            }
            if (what === 'delete') {
                const sure = await U().confirm({ title: 'Delete ' + m.name + '?', body: day(m.date) + ', ' + size(m) + '. This cannot be undone.', ok: 'Delete', okClass: 'stop' });
                if (!sure) return;
                await send('/api/maps/' + m.id, 'DELETE', {}, true);
                picked = false;
                loadList();
            }
        } catch (e) { failed(e); }
    }

    async function fieldsSheet() {
        let fields;
        try { fields = (await api('/api/maps/fields')).fields; } catch (e) { failed(e); return; }
        const s = sheet('<h3>Field boundaries</h3><p>Zipped shapefile, KML, KMZ or GeoJSON</p><div class="ou-list om-fields">' +
            (fields.length ? fields.map((f, i) => '<div class="ou-row"><span class="main"><span class="name">' + esc(f.name) + '</span><span class="meta">' + area(f.area_ha) +
                '</span></span><button type="button" class="ou-btn ghost slim" data-del="' + i + '">Delete</button></div>').join('')
                : '<div class="ou-row"><span class="meta">No fields yet</span></div>') + '</div>' +
            '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Done</button>' +
            '<label class="ou-btn navy">Add file<input type="file" accept=".zip,.kml,.kmz,.geojson,.json" hidden></label></div>');
        s.find('[data-a="no"]').addEventListener('click', s.close);
        const again = () => { s.close(); fieldsSheet(); loadList(); };
        s.all('[data-del]').forEach((b) => b.addEventListener('click', async () => {
            const name = fields[+b.dataset.del].name;
            if (!await U().confirm({ title: 'Delete ' + name + '?', body: 'Maps are kept.', ok: 'Delete', okClass: 'stop' })) return;
            send('/api/maps/fields/' + encodeURIComponent(name), 'DELETE', {}, true).then(again).catch(failed);
        }));
        s.find('input').addEventListener('change', (e) => {
            const form = new FormData();
            form.append('file', e.target.files[0]);
            e.target.value = '';
            api('/api/maps/fields', { method: 'POST', body: form }, true).then((r) => {
                U().toast('Added ' + r.fields.join(', '), 'success');
                again();
            }).catch(failed);
        });
    }

    // ---------- the boom layout (a settings panel) ----------
    async function boomPanel(box) {
        try { boom = await api('/api/maps/boom'); } catch (e) { box.innerHTML = '<p class="ou-hint">' + esc(e.message) + '</p>'; return; }
        const l = JSON.parse(JSON.stringify(boom.layout));
        const unset = l.view === null;
        if (unset) l.view = 1;
        if (boom.rig) boom.missing.forEach((o) => l.order.push(o));
        let each = Object.keys(l.offsets).length > 0;
        const metres = (v) => (Math.round(v * 100) / 100).toFixed(2).replace(/0$/, '');
        const even = (i) => ((i - (l.order.length - 1) / 2) * l.width) / l.order.length;
        const at = (o, i) => (l.offsets[o] === undefined ? even(i) : l.offsets[o]);

        const rows = [['view', 'Camera view width', 0.05, 0.1, 10], ['behind', 'Boom behind antenna', 0.1, -30, 30],
            ['right', 'Boom centre right of antenna', 0.1, -30, 30]];
        if (boom.rig) rows.unshift(['width', 'Boom width', 0.5, 0.5, 60]);
        else { rows[1][1] = 'Camera behind antenna'; rows[2][1] = 'Camera right of antenna'; }

        box.innerHTML = '<div class="ou-notices">' + (unset ? U().notice('info', '<b>Not set.</b> Save to show map area.') : '') + '</div>' +
            (boom.rig ? '<div class="ou-stack"><span class="ou-list-head">OWLs left to right, from behind</span><div class="om-order"></div>' +
                '<button type="button" class="ou-btn ghost slim" data-a="each"></button></div>' : '') +
            '<div class="ou-grid">' + rows.map((r) => '<div class="ou-f"><span class="lbl">' + r[1] + '</span><div class="ou-kstep" data-k="' + r[0] + '"></div></div>').join('') + '</div>' +
            '<p class="ou-hint">Use a minus for in front or left of the antenna</p>' +
            '<div class="ou-stack"><button type="button" class="ou-btn navy" data-a="save">Save</button></div>';

        function drawOrder() {
            const order = box.querySelector('.om-order');
            if (!order) return;
            order.classList.toggle('each', each);
            box.querySelector('[data-a="each"]').textContent = each ? 'Space evenly' : 'Set distances';
            order.innerHTML = l.order.length ? l.order.map((o, i) => '<div class="om-owl"><b>' + esc(opts.owlName ? opts.owlName(o) : o) + '</b>' +
                (each ? '<div class="ou-kstep" data-owl="' + i + '"></div>' : '<span>' + metres(at(o, i)) + ' m</span>') +
                '<div class="om-move"><button type="button" data-move="-1" data-i="' + i + '" aria-label="Move left"' + (i ? '' : ' disabled') + '>' + U().ICONS.back + '</button>' +
                '<button type="button" data-move="1" data-i="' + i + '" aria-label="Move right"' + (i < l.order.length - 1 ? '' : ' disabled') + '>' + U().ICONS.chev + '</button></div></div>').join('')
                : '<p class="ou-hint">No OWLs yet</p>';
            order.querySelectorAll('[data-move]').forEach((b) => b.addEventListener('click', () => {
                const i = +b.dataset.i;
                const j = i + (+b.dataset.move);
                const places = l.order.map(at);
                [l.order[i], l.order[j]] = [l.order[j], l.order[i]];
                if (each) l.order.forEach((o, k) => { l.offsets[o] = places[k]; });
                drawOrder();
            }));
            order.querySelectorAll('[data-owl]').forEach((s) => {
                const o = l.order[+s.dataset.owl];
                U().stepper(s, { value: Math.round(at(o, +s.dataset.owl) * 100) / 100, min: -30, max: 30, step: 0.05, unit: 'm', format: metres,
                    label: o + ' right of the boom centre', onChange: (v) => { l.offsets[o] = v; } });
            });
        }
        rows.forEach((r) => U().stepper(box.querySelector('[data-k="' + r[0] + '"]'), {
            value: l[r[0]], step: r[2], min: r[3], max: r[4], unit: 'm', format: metres, label: r[1] + ' (m)',
            onChange: (v) => { l[r[0]] = v; if (r[0] === 'width' && !each) drawOrder(); } }));
        const spacing = box.querySelector('[data-a="each"]');
        if (spacing) {
            spacing.addEventListener('click', () => {
                each = !each;
                l.offsets = {};
                if (each) l.order.forEach((o, i) => { l.offsets[o] = Math.round(even(i) * 100) / 100; });
                drawOrder();
            });
        }
        box.querySelector('[data-a="save"]').addEventListener('click', async () => {
            let made = [];
            try { made = (await api('/api/maps')).maps; } catch (e) { /* save it for new ones */ }
            const use = made.length ? await U().choose({ title: 'Apply to', choices: [
                { label: 'New maps only', value: 'new' },
                { label: 'All maps', hint: 'Updates ' + made.length + ' existing', value: 'all' }] }) : 'new';
            if (!use) return;
            try {
                boom = await send('/api/maps/boom', 'POST', Object.assign({ maps: use }, l));
                U().toast('Saved', 'success');
                drawn = {};
                boomPanel(box);
            } catch (e) { failed(e); }
        });
        drawOrder();
    }

    // ---------- which classes are weeds (AI models) ----------
    // The classes left out of the weed count, or null while that is not
    // known. changed(): called when it is.
    function leftOut(changed) {
        if (notWeeds === null && Date.now() - notWeedsAsked > 30000) {
            notWeedsAsked = Date.now();
            api('/api/maps/not_weeds').then((r) => { notWeeds = r.not_weeds; changed(); }).catch(() => { /* asked again later */ });
        }
        return notWeeds;
    }

    // One switch per class: on is a weed. Changes the counts only.
    function chooseWeeds(names, changed) {
        const same = (a, b) => a.trim().toLowerCase() === b.trim().toLowerCase();
        const s = sheet('<h3>Which classes are weeds?</h3><p>The rest get their own count. Outputs and maps do not change.</p><div class="ou-list om-weeds">' +
            names.map((n, i) => {
                const on = !(notWeeds || []).some((x) => same(x, n));
                return '<button type="button" class="ou-row" data-i="' + i + '" aria-pressed="' + on + '"><div class="main"><span class="name">' + esc(n) +
                    '</span></div><span class="ou-sw' + (on ? ' on' : '') + '"></span></button>';
            }).join('') + '</div><div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Cancel</button>' +
            '<button type="button" class="ou-btn navy" data-a="yes">Save</button></div>');
        s.all('[data-i]').forEach((b) => b.addEventListener('click', () => {
            const on = b.getAttribute('aria-pressed') !== 'true';
            b.setAttribute('aria-pressed', String(on));
            b.querySelector('.ou-sw').classList.toggle('on', on);
        }));
        s.find('[data-a="no"]').addEventListener('click', s.close);
        s.find('[data-a="yes"]').addEventListener('click', async () => {
            // Names only another OWL's model has stay as they are
            const list = (notWeeds || []).filter((x) => !names.some((n) => same(x, n)))
                .concat(s.all('[aria-pressed="false"]').map((b) => names[+b.dataset.i]));
            try {
                notWeeds = (await send('/api/maps/not_weeds', 'POST', { classes: list })).not_weeds;
                s.close();
                changed();
            } catch (e) { failed(e); }
        });
    }

    // ---------- on and off screen ----------
    // elements: {list, panel, notices}. o: {openBoom(), owlName(id)}
    function mount(elements, o) {
        el = elements;
        opts = o || {};
        buildPanel();
    }

    function show() {
        if (!el || timers.length) return;
        start();
        // Leaflet measures its box when told to, and the tab has just opened
        [0, 250, 700].forEach((ms) => setTimeout(() => { if (map) map.invalidateSize(); }, ms));
        setTimeout(() => { if (follow) fit(); }, 300);
        boom = null;
        loadList();
        timers = [setInterval(loadList, LIST_MS), setInterval(() => { const m = current(); if (m && m.live) loadLayer(); }, LIVE_MS)];
    }

    function hide() {
        timers.forEach(clearInterval);
        timers = [];
    }

    return { mount: mount, show: show, hide: hide, position: position, trail: trail, boomPanel: boomPanel, leftOut: leftOut, chooseWeeds: chooseWeeds };
}());
