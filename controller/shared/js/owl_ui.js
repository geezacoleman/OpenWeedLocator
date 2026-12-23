// ============================================
// OWL UI - shared behaviour of the redesigned standalone dashboard and
// networked controller (styles: /shared/css/owl_ui.css).
// Navigation, settings side list, switches, stat cells, sheets, hold to
// spray, the device-token retry and the AI models page renderer. Pure
// helpers: each dashboard passes in its own API calls (one OWL vs a fleet).
// Copy rules: sentence case, short labels, never ' · ' between items.
// ============================================

(function () {
    'use strict';

    const SVG = (body, extra) => '<svg viewBox="0 0 24 24" aria-hidden="true"' + (extra || '') + '>' + body + '</svg>';
    const STROKE = ' fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"';

    const ICONS = {
        power: SVG('<path d="M12 3.5v8"/><path d="M6.6 7a7.5 7.5 0 1 0 10.8 0"/>', ' fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"'),
        back: SVG('<path d="M15 4L7 12l8 8"/>', ' fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"'),
        chev: SVG('<path d="M9 5l7 7-7 7"/>', ' fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"'),
        warn: SVG('<path d="M12 3.5L2.8 19.5h18.4Z"/><path d="M12 10v4.2"/><circle cx="12" cy="17" r=".6" fill="currentColor"/>', STROKE),
        info: SVG('<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5"/><circle cx="12" cy="8" r=".6" fill="currentColor"/>', STROKE),
        field: SVG('<path d="M4.6 17a8 8 0 1 1 14.8 0"/><path d="M12 13.5 L15.4 9.6"/><circle cx="12" cy="13.5" r="1.6" fill="currentColor" stroke="none"/>', STROKE),
        data: SVG('<path d="M3.5 7.2c0-1 .8-1.7 1.7-1.7h3.9l2 2.1h7.7c1 0 1.7.8 1.7 1.7v7.5c0 1-.8 1.7-1.7 1.7H5.2c-1 0-1.7-.8-1.7-1.7Z"/><path d="M12 10.4v5"/><path d="M9.7 13.2L12 15.5l2.3-2.3"/>', STROKE),
        map: SVG('<path d="M12 20.5s-6.2-5.4-6.2-10.6a6.2 6.2 0 0 1 12.4 0c0 5.2-6.2 10.6-6.2 10.6Z"/><circle cx="12" cy="9.9" r="2.3"/>', STROKE),
        settings: SVG('<path d="M6 4.5v15M12 4.5v15M18 4.5v15"/><rect x="3.9" y="12.4" width="4.2" height="3.4" rx="1.1" fill="currentColor"/><rect x="9.9" y="6.6" width="4.2" height="3.4" rx="1.1" fill="currentColor"/><rect x="15.9" y="10.2" width="4.2" height="3.4" rx="1.1" fill="currentColor"/>', STROKE),
        leaf: SVG('<path d="M5 19c0-8 5-13.5 14-14-.5 9-6 14-14 14Z"/><path d="M5 19l7-7"/>', STROKE),
        ai: SVG('<rect x="6" y="6" width="12" height="12" rx="3"/><path d="M9.5 3v3M14.5 3v3M9.5 18v3M14.5 18v3M3 9.5h3M3 14.5h3M18 9.5h3M18 14.5h3"/>', STROKE),
        cam: SVG('<path d="M4 8h3l1.6-2.2h6.8L17 8h3v11H4Z"/><circle cx="12" cy="13.2" r="3.4"/>', STROKE),
        rec: SVG('<rect x="3.5" y="5" width="17" height="14" rx="3"/><circle cx="12" cy="12" r="3.2" fill="currentColor" stroke="none"/>', STROKE),
        file: SVG('<path d="M6 3.5h8l4 4V20.5H6Z"/><path d="M14 3.5v4h4"/>', STROKE),
        nozzle: SVG('<path d="M9 4h6v5l-3 3-3-3Z"/><path d="M8 16l-2 4M12 15v5M16 16l2 4"/>', STROKE),
        spray: SVG('<path d="M4 12h3l2-6 3 12 2-6h6"/>', STROKE),
        tool: SVG('<path d="M14.5 6.5a4 4 0 0 0 5 5L13 18a2.1 2.1 0 1 1-3-3l6.5-6.5Z"/><path d="M4 20l5-5"/>', STROKE),
        cloud: SVG('<path d="M7 18.5h10.5a4 4 0 0 0 .4-8 5.5 5.5 0 0 0-10.6-1.3A4.7 4.7 0 0 0 7 18.5Z"/>', STROKE),
        code: SVG('<path d="M8.5 7L3.5 12l5 5M15.5 7l5 5-5 5"/>', STROKE),
        chat: SVG('<path d="M4.5 5.5h15v10h-9l-4.5 3.5v-3.5h-1.5Z"/><path d="M8.5 9.5h7M8.5 12.5h4.5"/>', STROKE),
        full: SVG('<path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/>', STROKE),
        down: SVG('<path d="M12 4v11"/><path d="M7.5 11 12 15.5 16.5 11"/><path d="M5 19.5h14"/>', STROKE),
        crop: SVG('<path d="M6 3v13a2 2 0 0 0 2 2h13"/><path d="M3 6h13a2 2 0 0 1 2 2v13"/>', STROKE),
        tag: SVG('<path d="M3.5 12.2V4.5h7.7l9.3 9.3-7.7 7.7Z"/><circle cx="8" cy="9" r="1.4"/>', STROKE),
        bin: SVG('<path d="M4.5 7h15"/><path d="M9.5 7V4.5h5V7"/><path d="M6.5 7l1 13h9l1-13"/>', STROKE),
        upload: SVG('<path d="M12 15.5v-11"/><path d="M7.5 9 12 4.5 16.5 9"/><path d="M5 19.5h14"/>', STROKE),
    };

    const esc = (s) => String(s === undefined || s === null ? '' : s).replace(/[&<>"']/g,
        (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const SEP = '<i class="ou-sep"></i>';

    function joinSep(parts) {
        return parts.filter((p) => p !== null && p !== undefined && p !== '').map(esc).join(SEP);
    }

    function toast(message, type) {
        if (typeof showNotification === 'function') {
            showNotification(type === 'error' ? 'Error' : 'OWL', message, type || 'info', 3500);
        } else if (typeof showToast === 'function') {
            showToast(message, type || 'info');
        }
    }

    function safeStore(key, value) {
        try {
            if (value === undefined) return window.sessionStorage.getItem(key);
            if (value === null) window.sessionStorage.removeItem(key);
            else window.sessionStorage.setItem(key, value);
        } catch (e) { /* private window or blocked storage */ }
        return null;
    }

    // ---------- views (top bar nav) ----------
    // buttons: [data-view] inside nav; views: #view-<name>.ou-view
    function initNav(nav, onChange) {
        const buttons = Array.from(nav.querySelectorAll('[data-view]'));
        function show(name) {
            buttons.forEach((b) => b.setAttribute('aria-selected', String(b.dataset.view === name)));
            document.querySelectorAll('.ou-view').forEach((v) => v.classList.toggle('is-on', v.id === 'view-' + name));
            if (onChange) onChange(name);
        }
        buttons.forEach((b) => b.addEventListener('click', () => show(b.dataset.view)));
        return { show: show, current: () => (buttons.find((b) => b.getAttribute('aria-selected') === 'true') || {}).dataset };
    }

    // ---------- settings: side list + panel ----------
    // Wide: the list stays, the panel beside it changes. Narrow: the list is
    // a page of rows; a row opens its panel with a Back link.
    function initSettings(root, onOpen) {
        const side = root.querySelector('.ou-side');
        const buttons = Array.from(side.querySelectorAll('[data-panel]'));
        const narrow = () => window.matchMedia('(max-width: 839px)').matches;
        buttons.forEach((b) => {
            if (!b.querySelector('.chev')) b.insertAdjacentHTML('beforeend', '<span class="chev">' + ICONS.chev.replace('<svg', '<svg width="18" height="18"') + '</span>');
        });
        root.querySelectorAll('.ou-panel').forEach((panel) => {
            if (panel.querySelector('.ou-back')) return;
            const back = document.createElement('button');
            back.type = 'button';
            back.className = 'ou-back';
            back.innerHTML = ICONS.back + 'Settings';
            back.addEventListener('click', () => root.classList.remove('has-page'));
            panel.insertBefore(back, panel.firstChild);
        });
        function open(name, fromUser) {
            buttons.forEach((b) => b.setAttribute('aria-selected', String(b.dataset.panel === name)));
            root.querySelectorAll('.ou-panel').forEach((p) => p.classList.toggle('is-on', p.id === 'panel-' + name));
            if (fromUser && narrow()) {
                root.classList.add('has-page');
                window.scrollTo(0, 0);
            }
            if (onOpen) onOpen(name);
        }
        buttons.forEach((b) => b.addEventListener('click', () => open(b.dataset.panel, true)));
        return { open: open, current: () => (buttons.find((b) => b.getAttribute('aria-selected') === 'true') || {}).dataset };
    }

    function setBadge(root, panel, text, cls) {
        const btn = root.querySelector('.ou-side [data-panel="' + panel + '"]');
        if (!btn) return;
        let small = btn.querySelector('small');
        if (!text) { if (small) small.remove(); return; }
        if (!small) {
            small = document.createElement('small');
            btn.insertBefore(small, btn.querySelector('.chev'));
        }
        small.className = cls || '';
        small.textContent = text;
    }

    // ---------- switches, segmented, stat cells ----------
    function setSwitch(card, on, opts) {
        const o = opts || {};
        const sw = card.querySelector('.ou-sw');
        if (sw) {
            sw.classList.toggle('on', !!on);
            sw.classList.toggle('rec', !!o.rec);
        }
        card.setAttribute('aria-pressed', String(!!on));
        if (o.go !== undefined) card.classList.toggle('is-go', !!o.go);
    }

    function statCells(el, cells) {
        el.innerHTML = cells.map((c) => '<div class="' + esc(c.cls || '') + '"><span>' + esc(c.label) +
            '</span><b>' + esc(c.value === null || c.value === undefined || c.value === '' ? '--' : c.value) + '</b></div>').join('');
    }

    function labsHTML(chips, cls) {
        return (chips || []).map((c) => '<span class="ou-lab ' + (cls || '') + '">' + esc(c) + '</span>').join('');
    }

    function notice(kind, html) {
        const icon = kind === 'info' ? ICONS.info : ICONS.warn;
        return '<div class="ou-notice ' + (kind === 'warn' ? '' : kind) + '">' + icon + '<div>' + html + '</div></div>';
    }

    // ---------- formatting ----------
    function fmtGB(mb) {
        if (typeof mb !== 'number' || isNaN(mb)) return null;
        const gb = mb / 1024;
        return (gb >= 10 ? gb.toFixed(0) : gb.toFixed(1)) + ' GB';
    }
    function fmtBytes(bytes) {
        if (typeof bytes !== 'number') return '';
        if (bytes >= 1073741824) return (bytes / 1073741824).toFixed(1) + ' GB';
        if (bytes >= 1048576) return Math.round(bytes / 1048576) + ' MB';
        return Math.max(1, Math.round(bytes / 1024)) + ' KB';
    }
    function relTime(seconds) {
        if (typeof seconds !== 'number' || !isFinite(seconds) || seconds < 0) return 'Not seen yet';
        if (seconds < 60) return 'Seen just now';
        if (seconds < 3600) return 'Seen ' + Math.round(seconds / 60) + ' min ago';
        if (seconds < 86400) return 'Seen ' + Math.round(seconds / 3600) + ' h ago';
        return 'Seen ' + Math.round(seconds / 86400) + ' days ago';
    }
    function sessionWhen(date, time) {
        // date YYYYMMDD, time HHMMSS (may be empty)
        if (!date || date.length !== 8) return date || '';
        const d = new Date(+date.slice(0, 4), +date.slice(4, 6) - 1, +date.slice(6, 8));
        const today = new Date();
        const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
        const same = d.toDateString() === today.toDateString();
        const day = same ? 'Today' : d.getDate() + ' ' + months[d.getMonth()];
        return time && time.length >= 4 ? day + ', ' + time.slice(0, 2) + ':' + time.slice(2, 4) : day;
    }

    // ---------- detection modes ----------
    const MODE_LABELS = { gob: 'Colour detection', gog: 'AI detection', hybrid: 'Hybrid detection', lut: 'Painted detection' };
    function algoMode(algorithm) {
        if (algorithm === 'gog') return 'gog';
        if (algorithm === 'gog-hybrid') return 'hybrid';
        if (algorithm === 'lut') return 'lut';
        return 'gob';
    }

    // ---------- AI capability (utils/ai_capability.py) ----------
    // The Hailo-8 and Hailo-8L run AI. A Hailo-10H (AI HAT+ 2) needs another
    // runtime: shown as found but not supported; AI then runs on the CPU.
    const CHIP_NAMES = { hailo8: 'Hailo-8', hailo8l: 'Hailo-8L', hailo10h: 'Hailo-10H' };
    const HAILO_CHIPS = ['hailo8', 'hailo8l'];

    function canRunAI(ai) {
        if (!ai || typeof ai !== 'object' || !('accelerator' in ai)) return true;
        return ai.accelerator !== null && ai.accelerator !== undefined;
    }
    function aiReported(ai) { return !!(ai && typeof ai === 'object' && 'accelerator' in ai); }
    function isHailo(ai) { return !!(ai && HAILO_CHIPS.indexOf(ai.accelerator) !== -1); }

    // Where this OWL's AI runs, as a badge: {text, cls}
    function aiRunBadge(ai) {
        if (!aiReported(ai)) return { text: 'Checking', cls: 'c' };
        if (ai.status === 'fault') return { text: 'AI fault', cls: 'bad' };
        if (ai.status === 'degraded') return { text: 'CPU (Hailo down)', cls: 'w' };
        if (isHailo(ai)) return { text: 'Hailo', cls: 'h' };
        if (ai.accelerator === 'cpu') return { text: 'CPU', cls: 'c' };
        return { text: 'Needs AI', cls: 'w' };
    }

    // The capability card at the top of AI models: {icon, title, sub, notice}
    function aiSummary(ai) {
        if (!aiReported(ai)) {
            return { icon: 'grey', title: 'Checking AI', sub: 'Waiting for the OWL to report' };
        }
        const hailo = ai.hailo || {};
        const cpu = !!(ai.cpu && ai.cpu.installed);
        if (isHailo(ai)) {
            // The card fitted; ai.accelerator is the builds it loads, which
            // is hailo8l for a Hailo-8 held to Hailo-8L versions
            const held = hailo.chip === 'hailo8' && ai.accelerator === 'hailo8l';
            return { icon: '', title: CHIP_NAMES[hailo.chip] || CHIP_NAMES[ai.accelerator],
                     sub: held ? 'Runs Hailo-8L versions' : 'AI accelerator ready', state: 'hailo' };
        }
        if (hailo.present) {
            const name = CHIP_NAMES[hailo.chip];
            if (hailo.chip && HAILO_CHIPS.indexOf(hailo.chip) === -1) {
                return { icon: 'amber', title: name + ' found', sub: 'Not supported',
                         notice: ['warn', '<b>' + esc(name) + ' found, not supported.</b> ' +
                             (cpu ? 'AI runs on the CPU.' : 'AI isn\'t installed, so detection stays on colour.')],
                         state: cpu ? 'cpu' : 'none' };
            }
            return { icon: 'amber', title: name ? name + ' found' : 'Hailo card found', sub: 'Not set up yet',
                     notice: ['bad', '<b>The Hailo card isn\'t ready.</b> ' +
                         (cpu ? 'AI runs on the CPU until it is set up.' : 'Set it up to run AI on it.')],
                     setup: true, state: cpu ? 'cpu' : 'none' };
        }
        if (cpu) {
            return { icon: 'grey', title: 'CPU only', sub: 'No AI accelerator fitted', state: 'cpu',
                     notice: ['info', '<b>Slower than an AI accelerator.</b> Fine for testing. Drive slower when detecting with AI.'] };
        }
        return { icon: 'amber', title: 'AI isn\'t installed', sub: 'This OWL was set up without AI', state: 'none' };
    }

    // AI not at full health: retrying, degraded or slow (a fault shows as a
    // fault). Same words on every screen. who: 'owl-3: ' on a fleet screen.
    const AI_STATUS_HEAD = {
        retrying: 'The Hailo stopped. Trying it again.',
        degraded: 'AI is running on the CPU.',
        slow: 'AI can\'t keep up with the camera.',
    };
    function aiNotice(state, who, owlId) {
        const ai = state && state.ai;
        const head = ai && AI_STATUS_HEAD[ai.status];
        if (!head) return '';
        const retry = ai.status === 'degraded'
            ? ' <button type="button" class="lnk" data-act="retry-hailo"' + (owlId ? ' data-owl-id="' + esc(owlId) + '"' : '') +
              '>Try the Hailo again ›</button>' : '';
        return notice('warn', '<b>' + esc((who || '') + head) + '</b> ' + esc(ai.status_reason || '') + retry);
    }

    const WARNINGS = {
        no_labels: 'No class names. Add a .json with them.',
        labels_mismatch: 'Its class names don\'t match. Add a .json with them.',
        needs_8l_build: 'Needs a Hailo-8L version',
    };

    // Model rows for one OWL. state = system_stats or one OWL's state.
    // Grouped by model (ai.models) on firmware that reports it; one row per
    // file on older firmware (available_models).
    function modelRows(state) {
        const s = state || {};
        const ai = s.ai || {};
        const dl = s.model_download || {};
        const current = s.current_model || '';
        const grouped = Array.isArray(ai.models);
        let rows;
        if (grouped) {
            rows = ai.models.map((m) => {
                const files = (m.builds || []).map((b) => b.file);
                const runs = m.runs_on || null;
                const isCurrent = !!runs || m.name === current || files.indexOf(current) !== -1;
                const where = runs || m.will_run_on;
                const badge = !where ? { text: 'Can\'t run', cls: 'w' }
                    : where === 'cpu' ? { text: 'CPU', cls: 'c' } : { text: 'Hailo', cls: 'h' };
                let meta = isCurrent ? 'In use' : 'Ready';
                if (where && where !== 'cpu') meta += ' on the ' + (CHIP_NAMES[where] || 'Hailo');
                else if (where === 'cpu') meta += ' on the CPU';
                if (m.warning) meta = WARNINGS[m.warning] || m.warning;
                return { name: m.name, current: isCurrent, meta: meta, badge: badge, progress: null, files: files,
                         runOn: m.run_on || 'auto', hasHailo: (m.builds || []).some((b) => b.arch !== 'cpu') };
            });
        } else {
            const badge = aiRunBadge(ai);
            rows = (s.available_models || []).map((name) => ({
                name: name, current: name === current, badge: badge, progress: null, files: [name],
                meta: name === current ? 'In use' : /\.pt$/i.test(name) ? 'PyTorch model' : 'NCNN model',
            }));
        }
        const dlName = dl.model_name;
        if (dlName && dl.status === 'downloading' && !rows.some((r) => r.name === dlName || r.files.indexOf(dlName) !== -1)) {
            rows.push({ name: dlName, current: false, meta: '', badge: aiRunBadge(ai), progress: null, files: [dlName] });
        }
        rows.forEach((r) => {
            const mine = dlName && (r.name === dlName || r.files.indexOf(dlName) !== -1);
            if (mine && dl.status === 'downloading') {
                // progress comes from the OWL's state: force it to a 0-100 number
                const pct = Math.round(Math.max(0, Math.min(100, Number(dl.progress) || 0)));
                const n = Number(dl.file_count) || 1;
                r.meta = n > 1 ? 'Downloading file ' + ((Number(dl.file_index) || 0) + 1) + ' of ' + n : 'Downloading';
                r.badge = { text: pct + '%', cls: 'c' };
                r.progress = pct;
            } else if (mine && dl.status === 'error') {
                r.meta = dl.error ? 'Download failed: ' + dl.error : 'Download failed';
                r.badge = { text: 'Failed', cls: 'bad' };
            }
            if (!canRunAI(ai)) r.badge = { text: 'Needs AI', cls: 'w' };
        });
        return rows;
    }

    // Renders the whole AI models page for ONE OWL into `el`.
    // handlers: {setModel(name), toggleClass(name, all), toggleMapClass(name, all), installAI(), setupHailo(),
    //            uploadModel(file), deleteModel(name), setRunOn(name, value), retryHailo(), chooseWeeds(names)}
    function renderAIModels(el, state, handlers, opts) {
        const s = state || {};
        const o = opts || {};
        const h = handlers || {};
        const ai = s.ai || {};
        const sum = aiSummary(s.ai);
        const aiOn = s.algorithm === 'gog' || s.algorithm === 'gog-hybrid';
        const loop = typeof s.avg_loop_time_ms === 'number' && s.avg_loop_time_ms > 0 ? s.avg_loop_time_ms : null;
        const fps = typeof s.ai_fps === 'number' ? s.ai_fps : (loop ? 1000 / loop : null);
        const ms = typeof s.ai_inference_ms === 'number' ? s.ai_inference_ms : loop;
        const cells = [
            { label: 'Speed', value: aiOn && fps ? Math.round(fps) + ' fps' : null },
            { label: 'Per frame', value: aiOn && ms ? Math.round(ms) + ' ms' : null },
            { label: 'CPU', value: typeof s.cpu_temp === 'number' && s.cpu_temp > 0 ? Math.round(s.cpu_temp) + ' °C' : null },
        ];
        const storage = ai.model_storage || s.model_storage;
        if (storage && typeof storage.used_mb === 'number' && typeof storage.budget_mb === 'number') {
            cells.push({ label: 'Space used', value: fmtGB(storage.used_mb) + ' of ' + fmtGB(storage.budget_mb) });
        }
        const capCells = cells.map((c) => '<div><span>' + esc(c.label) + '</span><b>' + esc(c.value || '--') + '</b></div>').join('');
        const showCells = sum.state !== 'none';

        // A Run on / Delete the OWL refused in the last minute, with its reason
        const act = s.model_action;
        const refused = act && act.status === 'refused' && act.at && (Date.now() / 1000 - act.at) < 60
            ? notice('bad', '<b>' + esc(act.action === 'delete_model' ? 'Not deleted.' : 'Run on not changed.') + '</b> ' + esc(act.error || ''))
            : '';
        let left = aiNotice(s) + refused + '<div class="ou-card"><div class="ou-cap-head"><span class="ou-chip-ic ' + sum.icon + '">' + ICONS.ai +
            '</span><div style="flex:1;min-width:0"><div class="t1">' + esc(sum.title) + '</div><div class="t2">' + esc(sum.sub) +
            '</div></div></div>' + (showCells ? '<div class="ou-stats flat">' + capCells + '</div>' : '') + '</div>';
        if (sum.notice) left += notice(sum.notice[0], sum.notice[1]);
        const update = s.software_update || o.update || {};
        const updating = !!update.status && ['idle', 'complete', 'rolled_back', 'error'].indexOf(update.status) === -1;
        if (sum.setup && h.setupHailo) {
            left += updating
                ? '<div class="ou-card" style="padding:14px 16px;display:flex;flex-direction:column;gap:8px"><b>Setting up</b>' +
                  '<div class="ou-meter"><i style="width:40%"></i></div><span class="ou-hint">OWL will restart when done.</span></div>'
                : '<button class="ou-btn navy slim" type="button" data-ai="setup">Set up Hailo</button>' +
                  '<p class="ou-hint">Installs the Hailo driver and AI, then restarts. Needs internet. Detection keeps working meanwhile.</p>';
        }
        // Install AI: only when the OWL said it has no AI at all
        if (aiReported(s.ai) && !canRunAI(s.ai) && !sum.setup) {
            if (updating) {
                left += '<div class="ou-card" style="padding:14px 16px;display:flex;flex-direction:column;gap:8px">' +
                    '<b>Installing AI</b><div class="ou-meter"><i style="width:40%"></i></div>' +
                    '<span class="ou-hint">This takes 20 minutes or more. OWL will restart when done.</span></div>';
            } else if (update.status === 'rolled_back' || update.status === 'error') {
                left += notice('bad', '<b>Install AI did not finish.</b> ' + esc(update.error || 'The OWL went back to the previous version.')) +
                    (h.installAI ? '<button class="ou-btn navy slim" type="button" data-ai="install">Try again</button>' : '');
            } else if (h.installAI) {
                left += '<button class="ou-btn navy slim" type="button" data-ai="install">Install AI</button>' +
                    '<p class="ou-hint">Uses about 2 GB of data. Use Wi-Fi or a phone hotspot, not the router SIM. Colour detection keeps working.</p>';
            }
        }

        // Classes
        const classes = s.model_classes || {};
        const names = Object.keys(classes).map((k) => classes[k]);
        const chosen = o.pickedClasses || s.detect_classes || [];
        const picked = knownClasses(chosen, names);
        const hybrid = s.algorithm === 'gog-hybrid';
        const mapped = mappedClasses(s, o.pickedMap || s.map_classes, chosen, names);
        const canChooseMap = Array.isArray(s.map_classes) && !!h.toggleMapClass;
        let cls = '<span class="ou-list-head">Classes</span><div class="ou-list">';
        if (!names.length) {
            cls += '<div class="ou-classes"><span class="ou-hint">No model loaded</span></div></div>';
        } else {
            const sw = (attr, n, on, label, off) => '<button type="button" class="ou-clsw' + (on ? ' on' : '') + '" ' + attr + '="' + esc(n) +
                '" aria-pressed="' + on + '" aria-label="' + esc(label + ' ' + n) + '"' + (off ? ' disabled' : '') + '><span class="ou-sw' + (on ? ' on' : '') + '"></span></button>';
            const act = hybrid ? 'Crop' : 'Act on';
            cls += '<div class="ou-ctab"><div class="head"><span></span><span>' + act + '</span><span>Map</span></div>' + names.map((n) =>
                '<div><span class="name">' + esc(n) + '</span>' + sw('data-cls', n, !chosen.length || picked.indexOf(n) !== -1, act) +
                sw('data-mapcls', n, mapped.indexOf(n) !== -1, 'Map', !canChooseMap) + '</div>').join('') + '</div></div>';
            const hint = canChooseMap ? o.mapScope : 'Update this OWL to choose map classes';
            if (hint) cls += '<p class="ou-hint">' + hint + '</p>';
            if (h.chooseWeeds && o.notWeeds) {
                cls += '<div class="ou-list om-notweeds"><div class="ou-row"><div class="main"><span class="name">Not weeds</span><span class="meta">' +
                    esc(knownClasses(o.notWeeds, names).join(', ') || 'None') + '</span></div>' +
                    '<button type="button" class="ou-btn ghost slim" data-ai="weeds">Change</button></div></div>';
            }
        }

        // Models list
        const rows = modelRows(s);
        let list = '<span class="ou-list-head">On this OWL</span><div class="ou-list">';
        if (!rows.length) {
            list += '<div class="ou-row"><div class="main"><span class="name">No models yet</span><span class="meta">' +
                esc(o.noModelsHint || 'Add a model, send one from Noktura, or copy one to models/.') + '</span></div></div>';
        }
        rows.forEach((r) => {
            list += '<button type="button" class="ou-row" data-model="' + esc(r.name) + '"><span class="ou-radio' + (r.current ? ' on' : '') +
                '"></span><div class="main"><span class="name">' + esc(r.name) + '</span><span class="meta">' + esc(r.meta) +
                '</span></div><span class="ou-run ' + esc(r.badge.cls) + '">' + esc(r.badge.text) + '</span></button>';
            if (r.progress !== null) list += '<div class="ou-rowx"><div class="ou-meter"><i style="width:' + Math.max(0, Math.min(100, Number(r.progress) || 0)) + '%"></i></div></div>';
        });
        list += '</div>';
        if (h.uploadModel) {
            list += '<label class="ou-btn navy slim" style="margin-top:10px">Add a model' +
                '<input type="file" data-ai="upload" accept=".pt,.zip,.hef,.json" hidden></label>' +
                '<p class="ou-hint">A .pt, an NCNN or Hailo zip, a .hef, or a .json with class names.</p>';
        }

        // Advanced: where each model runs, and deleting models
        const adv = rows.filter((r) => r.files && (r.hasHailo !== undefined));
        if (adv.length && (h.setRunOn || h.deleteModel)) {
            let a = '<details class="ou-adv" style="margin-top:12px"' + (o.advancedOpen ? ' open' : '') + '><summary class="ou-list-head">Advanced</summary><div class="ou-list">';
            adv.forEach((r) => {
                a += '<div class="ou-rowx" style="flex-wrap:wrap;gap:8px"><span style="flex:1;min-width:120px;font-weight:600">' + esc(r.name) + '</span>';
                if (h.setRunOn && isHailo(ai) && r.hasHailo) {
                    a += '<div class="ou-mini">' + ['auto', 'hailo', 'cpu'].map((v) =>
                        '<button type="button" data-runon="' + v + '" data-for="' + esc(r.name) + '" class="' + (r.runOn === v ? 'on' : '') + '">' +
                        (v === 'auto' ? 'Auto' : v === 'hailo' ? 'Hailo' : 'CPU') + '</button>').join('') + '</div>';
                }
                if (h.deleteModel) {
                    a += r.current ? '<span class="ou-hint">In use</span>'
                        : '<button type="button" class="ou-btn ghost slim" data-del="' + esc(r.name) + '">Delete</button>';
                }
                a += '</div>';
            });
            a += '</div><p class="ou-hint">Auto runs a Hailo version on the Hailo and anything else on the CPU.</p></details>';
            list += a;
        }

        el.innerHTML = '<div class="ou-two"><div class="ou-stack">' + left + cls + '</div><div class="ou-stack">' + list +
            (o.extraRight || '') + '</div></div>' + (o.extraBottom || '');

        el.querySelectorAll('[data-model]').forEach((b) => b.addEventListener('click', () => {
            if (h.setModel && !b.querySelector('.ou-radio.on')) h.setModel(b.dataset.model);
        }));
        el.querySelectorAll('[data-cls]').forEach((b) => b.addEventListener('click', () => {
            if (h.toggleClass) h.toggleClass(b.dataset.cls, names);
        }));
        el.querySelectorAll('[data-mapcls]').forEach((b) => b.addEventListener('click', () => h.toggleMapClass(b.dataset.mapcls, names)));
        const weeds = el.querySelector('[data-ai="weeds"]');
        if (weeds) weeds.addEventListener('click', () => h.chooseWeeds(names));
        const install = el.querySelector('[data-ai="install"]');
        if (install) install.addEventListener('click', () => h.installAI());
        const setup = el.querySelector('[data-ai="setup"]');
        if (setup) setup.addEventListener('click', () => h.setupHailo());
        const upload = el.querySelector('[data-ai="upload"]');
        if (upload) upload.addEventListener('change', () => { if (upload.files[0]) h.uploadModel(upload.files[0]); });
        el.querySelectorAll('[data-runon]').forEach((b) => b.addEventListener('click', () => {
            if (!b.classList.contains('on')) h.setRunOn(b.dataset.for, b.dataset.runon);
        }));
        el.querySelectorAll('[data-del]').forEach((b) => b.addEventListener('click', () => h.deleteModel(b.dataset.del)));
        el.querySelectorAll('[data-act="retry-hailo"]').forEach((b) => b.addEventListener('click', () => {
            if (h.retryHailo) h.retryHailo();
        }));
    }

    // The picked names this model has, spelled the model's way
    function knownClasses(picked, all) {
        const want = (picked || []).map((n) => String(n).trim().toLowerCase());
        return all.filter((n) => want.indexOf(n.toLowerCase()) !== -1);
    }

    // Class selection rule: empty list = everything. Toggling from "all"
    // leaves every other class on. Names the model does not have are dropped.
    function toggleClass(picked, name, all) {
        let next = picked && picked.length ? knownClasses(picked, all) : all.slice();
        const i = next.indexOf(name);
        if (i === -1) next.push(name); else next.splice(i, 1);
        if (next.length === all.length) next = [];
        return next;
    }

    // The classes of this model that go on the map. None chosen: the ones it
    // acts on, or in Hybrid only the weeds colour detection finds.
    function mappedClasses(state, picked, acted, all) {
        if (picked && picked.length) return knownClasses(picked, all);
        if ((state || {}).algorithm === 'gog-hybrid') return [];
        return acted && acted.length ? knownClasses(acted, all) : all.slice();
    }

    // The Map list after one switch. It is the rig's, so names only another
    // OWL's model has stay on it. Resolves to null to leave things as they are.
    async function chooseMapClass(state, picked, acted, name, all) {
        const now = mappedClasses(state, picked, acted, all);
        const here = now.indexOf(name) === -1 ? now.concat(name) : now.filter((n) => n !== name);
        const known = all.map((n) => n.toLowerCase());
        const next = here.concat((picked || []).filter((n) => known.indexOf(String(n).trim().toLowerCase()) === -1));
        if (!next.length && state.algorithm !== 'gog-hybrid') {
            const ok = await confirmSheet({ title: 'No classes to map', body: 'Map the classes it acts on instead?', ok: 'Map those', cancel: 'Go back' });
            if (!ok) return null;
        }
        return next;
    }

    // toggleClass, asking first when it would turn the last class off.
    // Resolves to the new list, or null to leave things as they are.
    async function chooseClass(picked, name, all, algorithm) {
        const known = knownClasses(picked, all);
        if (known.length === 1 && known[0] === name && all.length > 1) {
            const ok = await confirmSheet({
                title: 'No classes selected',
                body: algorithm === 'gog-hybrid'
                    ? 'All detections will count as crop.'
                    : 'OWL will act on everything, crop included.',
                ok: algorithm === 'gog-hybrid' ? 'Treat all as crop' : 'Act on everything',
                okClass: algorithm === 'gog-hybrid' ? 'navy' : 'stop', cancel: 'Go back',
            });
            if (!ok) return null;
        }
        return toggleClass(picked, name, all);
    }

    // ---------- sheets ----------
    // confirm({title, body, ok, okClass, cancel, countdown}) -> Promise<bool>
    function confirmSheet(opts) {
        const o = opts || {};
        return new Promise((resolve) => {
            const scrim = document.createElement('div');
            scrim.className = 'ou-scrim';
            scrim.innerHTML = '<div class="ou-modal" role="dialog" aria-modal="true"><h3>' + esc(o.title) + '</h3>' +
                (o.body ? '<p>' + esc(o.body) + '</p>' : '') + (o.html || '') +
                '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">' + esc(o.cancel || 'Cancel') +
                '</button><button type="button" class="ou-btn ' + (o.okClass || 'navy') + '" data-a="yes">' + esc(o.ok || 'OK') + '</button></div></div>';
            (document.querySelector('.ou-app') || document.body).appendChild(scrim);
            const yes = scrim.querySelector('[data-a="yes"]');
            let timer = null;
            if (o.countdown) {
                let left = o.countdown;
                yes.disabled = true;
                yes.textContent = (o.ok || 'OK') + ' (' + left + ')';
                timer = setInterval(() => {
                    left -= 1;
                    if (left <= 0) { clearInterval(timer); yes.disabled = false; yes.textContent = o.ok || 'OK'; }
                    else yes.textContent = (o.ok || 'OK') + ' (' + left + ')';
                }, 1000);
            }
            function done(v) { if (timer) clearInterval(timer); scrim.remove(); resolve(v); }
            yes.addEventListener('click', () => done(true));
            scrim.querySelector('[data-a="no"]').addEventListener('click', () => done(false));
            scrim.addEventListener('click', (e) => { if (e.target === scrim) done(false); });
        });
    }

    // choices sheet: [{label, hint, value, cls}] -> Promise<value|null>
    function choiceSheet(opts) {
        const o = opts || {};
        return new Promise((resolve) => {
            const scrim = document.createElement('div');
            scrim.className = 'ou-scrim';
            scrim.innerHTML = '<div class="ou-modal" role="dialog" aria-modal="true"><h3>' + esc(o.title) + '</h3>' +
                (o.body ? '<p>' + esc(o.body) + '</p>' : '') + '<div class="ou-list">' +
                (o.choices || []).map((c, i) => '<button type="button" class="ou-row" data-i="' + i + '"><div class="main"><span class="name"' +
                    (c.danger ? ' style="color:var(--ou-bad)"' : '') + '>' + esc(c.label) + '</span>' +
                    (c.hint ? '<span class="meta">' + esc(c.hint) + '</span>' : '') + '</div>' + ICONS.chev.replace('<svg', '<svg width="18" height="18" style="color:#B4BEC9"') + '</button>').join('') +
                '</div><div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Cancel</button></div></div>';
            (document.querySelector('.ou-app') || document.body).appendChild(scrim);
            function done(v) { scrim.remove(); resolve(v); }
            scrim.querySelectorAll('[data-i]').forEach((b) => b.addEventListener('click', () => done(o.choices[+b.dataset.i].value)));
            scrim.querySelector('[data-a="no"]').addEventListener('click', () => done(null));
            scrim.addEventListener('click', (e) => { if (e.target === scrim) done(null); });
        });
    }

    // Asks for the nozzle distance behind the camera when travel timing is
    // possible and nobody has entered it (the OWL would time sprays for the
    // 0 cm default). nozzleDistanceSheet({value}) -> Promise<number|null>:
    // the distance to save, or null for "Later".
    function nozzleDistanceSheet(opts) {
        const o = opts || {};
        return new Promise((resolve) => {
            const scrim = document.createElement('div');
            scrim.className = 'ou-scrim';
            scrim.id = 'nozzleDistanceSheet';
            scrim.innerHTML = '<div class="ou-modal" role="dialog" aria-modal="true"><h3>Set the output distance</h3>' +
                '<p>With a GPS speed, each actuation waits for the weed to travel from the camera to the outputs. ' +
                'Nobody has entered that distance, so the OWL is using <b>' + esc(o.value) + ' cm</b>. ' +
                'If yours is different, outputs switch early or late.</p>' +
                '<p class="ou-hint">Measure along the ground from the middle of the camera\'s view back to where the outputs act.</p>' +
                '<div class="ou-f"><span class="lbl">Outputs behind the camera (cm)</span><div class="ou-kstep" data-nd></div></div>' +
                '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Later</button>' +
                '<button type="button" class="ou-btn navy" data-a="yes">Save distance</button></div></div>';
            (document.querySelector('.ou-app') || document.body).appendChild(scrim);
            const step = stepper(scrim.querySelector('[data-nd]'), {
                value: o.value, min: 0, max: 200, step: 1, unit: 'cm',
                label: 'Outputs behind the camera (cm)', onChange: () => {},
            });
            function done(v) { scrim.remove(); resolve(v); }
            scrim.querySelector('[data-a="yes"]').addEventListener('click', () => done(step.get()));
            scrim.querySelector('[data-a="no"]').addEventListener('click', () => done(null));
        });
    }

    // Shows nozzleDistanceSheet at most once per page load, and never over a
    // rig that is spraying (the Dashboard notice covers that case).
    // o: {needed, spraying, value, save(cm) -> Promise}
    let nozzleDistanceAsked = false;
    function askNozzleDistance(o) {
        if (nozzleDistanceAsked || !o.needed || o.spraying) return;
        if (document.querySelector('.ou-scrim')) return;      // another sheet is open
        nozzleDistanceAsked = true;
        nozzleDistanceSheet({ value: o.value }).then((cm) => { if (cm !== null) o.save(cm); });
    }

    // prompt({title, body, label, password}) -> Promise<string|null>
    function promptSheet(opts) {
        const o = opts || {};
        return new Promise((resolve) => {
            const scrim = document.createElement('div');
            scrim.className = 'ou-scrim';
            scrim.innerHTML = '<div class="ou-modal" role="dialog" aria-modal="true"><h3>' + esc(o.title) + '</h3>' +
                (o.body ? '<p>' + esc(o.body) + '</p>' : '') +
                '<input class="ou-input" type="' + (o.password ? 'password' : 'text') + '" data-numpad autocomplete="off" aria-label="' + esc(o.label || o.title) + '">' +
                '<div class="ou-modal-foot"><button type="button" class="ou-btn ghost" data-a="no">Cancel</button>' +
                '<button type="button" class="ou-btn navy" data-a="yes">' + esc(o.ok || 'OK') + '</button></div></div>';
            (document.querySelector('.ou-app') || document.body).appendChild(scrim);
            const input = scrim.querySelector('input');
            input.dataset.label = o.label || o.title || '';
            function done(v) { scrim.remove(); resolve(v); }
            scrim.querySelector('[data-a="yes"]').addEventListener('click', () => done(input.value));
            scrim.querySelector('[data-a="no"]').addEventListener('click', () => done(null));
        });
    }

    // ---------- device token (standalone guarded routes) ----------
    // Shut down, reboot, Install AI, delete session and network reset need
    // the unit's device token when it has one. The kiosk browser has none:
    // on a 403 the driver types the hotspot password once and the OWL hands
    // the token back (POST /api/settings/token, the app's recovery path).
    const TOKEN_KEY = 'owl-device-token';
    async function guardedFetch(url, options) {
        const opts = Object.assign({ method: 'POST' }, options || {});
        const attempt = () => {
            const headers = Object.assign({}, opts.headers || {});
            const token = safeStore(TOKEN_KEY);
            if (token) headers['X-Device-Token'] = token;
            return fetch(url, Object.assign({}, opts, { headers: headers }));
        };
        let res = await attempt();
        if (res.status !== 403) return res;
        let body = {};
        try { body = await res.clone().json(); } catch (e) { /* not JSON */ }
        if (!/token/i.test(String(body.error || ''))) return res;
        // No token on the OWL to earn: a password prompt could not help
        if (body.error === 'device_token_missing') {
            toast(body.detail || 'This OWL has no device token. Restart it and try again.', 'error');
            return res;
        }
        const password = await promptSheet({
            title: 'Hotspot password', password: true, ok: 'Continue', label: 'Hotspot password',
            body: 'This OWL is protected. Type its Wi-Fi hotspot password once to continue.',
        });
        if (!password) return res;
        const tr = await fetch('/api/settings/token', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ hotspot_password: password }),
        });
        const td = await tr.json().catch(() => ({}));
        if (!tr.ok || !td.device_token) {
            const error = td.detail || td.error || 'Wrong hotspot password';
            toast(error, 'error');
            // The caller shows this answer, not the first refusal's
            return new Response(JSON.stringify({ success: false, error: error }),
                { status: tr.ok ? 403 : tr.status, headers: { 'Content-Type': 'application/json' } });
        }
        safeStore(TOKEN_KEY, td.device_token);
        res = await attempt();
        return res;
    }

    // ---------- hold to spray ----------
    // Spray while held; release, cancel or the page hiding stops it, and
    // o.maxMs if given (timed nozzle tests only). Hold to spray has no
    // maxMs: no maximum on-time, held for a minute it sprays for a minute.
    // o.renew (optional) runs every renewMs while held: the OWL holds the
    // nozzles on a short lease and turns them off by itself when the renews
    // stop, so a phone that walks out of range cannot leave them on.
    // The pointer is captured, so a gloved finger sliding a little off the
    // button keeps spraying instead of cutting out.
    function hold(btn, o) {
        let timer = null;
        let tick = null;
        let renew = null;
        let on = false;
        const maxMs = o.maxMs || 0;
        const renewMs = o.renewMs || 1000;
        const label = btn.querySelector('small');
        const idle = label ? label.textContent : '';
        function start(e) {
            if (e) e.preventDefault();
            if (on) return;
            on = true;
            if (e && e.pointerId !== undefined && btn.setPointerCapture) {
                try { btn.setPointerCapture(e.pointerId); } catch (err) { /* not capturable */ }
            }
            btn.classList.add('is-on');
            o.start();
            const t0 = Date.now();
            if (o.renew) renew = setInterval(o.renew, renewMs);
            if (maxMs) {
                timer = setTimeout(stop, maxMs);
                tick = setInterval(() => {
                    if (label) label.textContent = 'Outputs on. Stops in ' + Math.max(0, Math.ceil((maxMs - (Date.now() - t0)) / 1000)) + ' s';
                }, 250);
            } else if (label) {
                label.textContent = 'Outputs on. Let go to stop';
            }
        }
        function stop() {
            if (!on) return;
            on = false;
            clearTimeout(timer);
            clearInterval(tick);
            clearInterval(renew);
            btn.classList.remove('is-on');
            if (label) label.textContent = idle;
            o.stop();
        }
        btn.addEventListener('pointerdown', start);
        ['pointerup', 'pointerleave', 'pointercancel'].forEach((ev) => btn.addEventListener(ev, stop));
        btn.addEventListener('keydown', (e) => { if (e.key === ' ' || e.key === 'Enter') start(e); });
        btn.addEventListener('keyup', stop);
        window.addEventListener('blur', stop);
        document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
        return { stop: stop };
    }

    // ---------- why spraying stopped ----------
    // The OWL's spray block (v3.27): request, effective, reason. Returns the
    // notice text for a request the OWL cleared or refused, or '' when there
    // is nothing to say. Never resumes anything: it tells the operator what
    // to press. A fault that is still active has its own notice.
    const SPRAY_REASONS = {
        switch_off: 'Switch is off. Turn it on to detect.',
        firstboot: 'Finish setup in the OWL app to use detection.',
        setup_finished: 'Setup finished. Detection is off.',
        link_lost: 'All outputs on stopped: lost contact with the controller.',
        switch_on: 'Map only stopped: cab switch on.',
    };
    function sprayNotice(d) {
        const spray = d && d.spray;
        if (!spray || !spray.reason || spray.request !== 'off') return '';
        if (SPRAY_REASONS[spray.reason]) return SPRAY_REASONS[spray.reason];
        if (String(spray.reason).indexOf('fault:') === 0) {
            if (d.fault) return '';  // the fault notice already says the nozzles are off
            return 'Detection stopped: ' + String(spray.reason_text || 'fault').toLowerCase() + '.';
        }
        return '';
    }

    // ---------- Map only and the detection log ----------
    // spray.request 'map': detection runs for the map, every output off.
    // o.mapping (utils/detection_log.py status()) is missing on OWLs too old
    // for it.
    const isMapping = (o) => !!(o && o.spray && o.spray.request === 'map');
    const canMap = (o) => !!(o && o.mapping && typeof o.mapping === 'object');

    // What there is to say about Map only and the log, as notices. owls: the
    // connected OWLs; name(o) names one. The same thing said by every OWL is
    // one line. full: on the Map tab, everything about the log.
    function mapNotices(owls, name, full) {
        const said = [];
        const say = (o, kind, bold, rest) => {
            const same = said.find((n) => n.bold === bold && n.rest === rest);
            if (same) same.from.push(o);
            else said.push({ kind: kind, bold: bold, rest: rest, from: [o] });
        };
        // The Map tab's card says so already, unless it is only some of them
        if (!full || !owls.every(isMapping)) owls.filter(isMapping).forEach((o) => say(o, 'info', 'Map only is on.', 'Outputs are off.'));
        owls.forEach((o) => {
            const spray = o.spray || {};
            const log = o.mapping || {};
            if (spray.map_ended_by_switch && (spray.request === 'spot' || spray.request === 'blanket')) {
                say(o, 'warn', 'Map only ended: cab switch on.',
                    spray.request === 'spot' ? 'Outputs will switch on.' : 'All outputs are on.');
            }
            if (spray.refusal && spray.refusal.request === 'map') {
                say(o, 'warn', 'Map only did not start.', spray.refusal.reason_text + '.');
            }
            if (log.on && log.error) say(o, 'bad', log.error, '');
            if (log.on && log.position === false && (full || isMapping(o))) {
                say(o, 'warn', 'No GPS position.', 'Nothing is mapped.');
            }
            if (full && log.on && log.capped) {
                say(o, 'info', 'Very many detections.', 'The most common classes show as density only.');
            }
            if (full && !canMap(o) && owls.some(isMapping)) {
                say(o, 'warn', 'Update this OWL to use Map only.', 'Its detection is off.');
            }
        });
        return said.map((n) => notice(n.kind, '<b>' +
            esc(n.from.length < owls.length ? n.from.map(name).join(', ') + ': ' : '') + esc(n.bold) + '</b> ' + esc(n.rest)));
    }

    // The Map tab's card. owls: the connected OWLs; silent: what to say when
    // their state is too old to show (a tap still sends the same)
    function renderMapCard(el, owls, name, silent) {
        const able = owls.filter(canMap);
        const mapping = owls.filter(isMapping).length;
        const on = mapping > 0;
        setSwitch(el.card, on, { go: on });
        el.card.disabled = !able.length;
        el.hint.textContent = silent ? silent
            : !owls.length ? 'No OWL connected'
            : !able.length ? 'Update OWL to use Map only'
            : on && mapping < owls.length ? 'On for ' + mapping + ' of ' + owls.length + ' OWLs'
            : on ? 'Mapping, outputs off' : 'Maps detections, outputs off';
        const html = silent ? '' : mapNotices(owls, name, true).slice(0, 4).join('');
        if (el.notices.dataset.html !== html) { el.notices.dataset.html = html; el.notices.innerHTML = html; }
    }

    // ---------- press and hold to repeat (stepper − / +) ----------
    // One step on press; held, it repeats and speeds up, so a gloved finger
    // can make one small change or a large one.
    function repeatPress(btn, fn) {
        let timer = null;
        let count = 0;
        function stop() { clearTimeout(timer); timer = null; }
        function tick() {
            count += 1;
            fn();
            timer = setTimeout(tick, count < 6 ? 140 : 50);
        }
        btn.addEventListener('pointerdown', (e) => {
            if (e.button !== undefined && e.button !== 0) return;
            e.preventDefault();
            stop();
            count = 0;
            fn();
            timer = setTimeout(tick, 420);
        });
        ['pointerup', 'pointerleave', 'pointercancel'].forEach((ev) => btn.addEventListener(ev, stop));
        btn.addEventListener('keydown', (e) => { if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); fn(); } });
        window.addEventListener('blur', stop);
    }

    // Type a number on the kiosk numpad (or a plain prompt off the kiosk).
    // o: {label, value, min, max, decimals} -> Promise<number|null>
    function typeNumber(o) {
        return new Promise((resolve) => {
            if (typeof Numpad === 'undefined') {
                promptSheet({ title: o.label || 'Value', label: o.label }).then((text) => {
                    const n = parseFloat(text);
                    resolve(text === null || isNaN(n) ? null : Math.min(o.max, Math.max(o.min, n)));
                });
                return;
            }
            const input = document.createElement('input');
            input.type = 'number';
            input.min = o.min;
            input.max = o.max;
            input.step = o.decimals ? 'any' : '1';
            input.value = o.value === null || o.value === undefined ? '' : o.value;
            input.dataset.label = o.label || '';
            input.addEventListener('change', () => {
                const n = parseFloat(input.value);
                resolve(isNaN(n) ? null : n);
            }, { once: true });
            Numpad.open(input);
        });
    }

    // ---------- stepper (kstep) ----------
    // o: {value, min, max, step, format, unit, label, settleMs, onChange}.
    // settleMs: onChange once the taps stop, not on every step. A value
    // pushed in by a poll (set) waits until the last tap is 4 s old.
    function stepper(el, o) {
        el.innerHTML = '<button type="button" aria-label="Less">−</button><button type="button" class="v" aria-label="Type a value"></button><button type="button" aria-label="More">+</button>';
        const [minus, out, plus] = el.querySelectorAll('button');
        let value = o.value;
        let touchedAt = 0;
        let settle = null;
        function render() {
            out.innerHTML = (value === null || value === undefined ? '--' : esc(o.format ? o.format(value) : value)) +
                (o.unit ? '<small>' + esc(o.unit) + '</small>' : '');
        }
        function change(next) {
            next = Math.round(Math.min(o.max, Math.max(o.min, next)) * 1000) / 1000;
            if (next === value) return;
            value = next;
            touchedAt = Date.now();
            render();
            if (!o.settleMs) { o.onChange(value); return; }
            clearTimeout(settle);
            settle = setTimeout(() => o.onChange(value), o.settleMs);
        }
        const off = () => el.classList.contains('is-off') || value === null || value === undefined;
        repeatPress(minus, () => { if (!off()) change(value - o.step); });
        repeatPress(plus, () => { if (!off()) change(value + o.step); });
        out.addEventListener('click', async () => {
            if (off()) return;
            const n = await typeNumber({ label: o.label, value: value, min: o.min, max: o.max, decimals: o.step < 1 });
            if (n !== null) change(n);
        });
        render();
        return {
            set: (v) => { if (Date.now() - touchedAt < 4000) return; value = v; render(); },
            get: () => value,
            disable: (yes) => el.classList.toggle('is-off', !!yes),
        };
    }

    // ---------- parameter steppers (Colour tuning, AI confidence, crop buffer) ----------
    // Markup: <div class="ou-kstep" data-pstep="exg_min" data-step="1" data-label="Green from"></div>
    // Values live in the dashboard's configParams. o: {params,
    // stepValue(p, value, delta), render(name), commit(name, value),
    // touched(name)}: render on every step, touched on every user change
    // (snap-back guard), commit once the taps stop.
    // A colour minimum never passes its maximum (RANGE_PAIRS).
    const RANGE_PAIRS = { exg_min: 'exg_max', hue_min: 'hue_max', saturation_min: 'saturation_max', brightness_min: 'brightness_max' };
    const RANGE_PAIRS_REV = Object.keys(RANGE_PAIRS).reduce((m, k) => { m[RANGE_PAIRS[k]] = k; return m; }, {});

    function paramSteppers(root, o) {
        const timers = {};
        function set(name, val) {
            const p = o.params[name];
            if (!p) return;
            if (RANGE_PAIRS[name] && o.params[RANGE_PAIRS[name]]) val = Math.min(val, o.params[RANGE_PAIRS[name]].value);
            if (RANGE_PAIRS_REV[name] && o.params[RANGE_PAIRS_REV[name]]) val = Math.max(val, o.params[RANGE_PAIRS_REV[name]].value);
            val = Math.min(p.max, Math.max(p.min, val));
            if (val === p.value) return;
            p.value = val;
            o.render(name);
            o.touched(name);
            clearTimeout(timers[name]);
            timers[name] = setTimeout(() => o.commit(name, p.value), 350);
        }
        root.querySelectorAll('[data-pstep]').forEach((el) => {
            const name = el.dataset.pstep;
            const step = Number(el.dataset.step || 1);
            el.innerHTML = '<button type="button" data-d="-1" aria-label="Less">−</button>' +
                '<button type="button" class="v" data-pval="' + esc(name) + '" aria-label="Type a value">--</button>' +
                '<button type="button" data-d="1" aria-label="More">+</button>';
            el.querySelectorAll('[data-d]').forEach((b) => repeatPress(b, () => {
                const p = o.params[name];
                if (!p || el.classList.contains('is-off')) return;
                set(name, o.stepValue(p, p.value, Number(b.dataset.d) * step));
            }));
            el.querySelector('.v').addEventListener('click', async () => {
                const p = o.params[name];
                if (!p || el.classList.contains('is-off')) return;
                const n = await typeNumber({ label: el.dataset.label, value: p.value, min: p.min, max: p.max, decimals: p.decimals });
                if (n !== null) set(name, p.decimals ? n : Math.round(n));
            });
            o.render(name);
        });
    }

    // Colour tuning shows the settings the running mode uses (Painted: its
    // sensitivity and the smallest weed; AI: none, it says where to look).
    // AI confidence and crop buffer stay on screen, greyed with the reason,
    // wherever the mode does not use them. algorithm: the [System] value,
    // or 'lut' while the Painted panel is open.
    function showModeSettings(algorithm) {
        document.querySelectorAll('#colourSteppers [data-gob]').forEach((el) => {
            el.style.display = (algorithm === 'lut' || algorithm === 'gog') ? 'none' : '';
        });
        const minSize = document.getElementById('min-weed-size-slider-group');
        if (minSize) minSize.style.display = algorithm === 'gog' ? 'none' : '';
        const lut = document.getElementById('lut-sensitivity-slider-group');
        if (lut) lut.style.display = algorithm === 'lut' ? '' : 'none';
        const notes = document.getElementById('colourNotices');
        if (notes) {
            const html = algorithm === 'gog' ? notice('info', '<b>AI detection is on.</b> Colour settings are not used. ' +
                'AI confidence is on the Dashboard and under AI models.') : '';
            if (notes.dataset.html !== html) { notes.dataset.html = html; notes.innerHTML = html; }
        }
        const ai = algorithm === 'gog' || algorithm === 'gog-hybrid';
        document.querySelectorAll('[data-pstep="confidence"]').forEach((el) => stepOff(el, !ai, 'AI and Hybrid only'));
        document.querySelectorAll('[data-pstep="crop_buffer_px"]').forEach((el) => stepOff(el, algorithm !== 'gog-hybrid', 'Hybrid only'));
    }

    // Every value display of one parameter (data-pval), so the same value
    // can sit on Dashboard and in Settings
    function showParam(name, text) {
        document.querySelectorAll('[data-pval="' + name + '"]').forEach((el) => { el.textContent = text; });
    }

    // Disable a stepper (shown greyed, never hidden) with a reason under it
    function stepOff(el, off, why) {
        if (!el) return;
        el.classList.toggle('is-off', !!off);
        const box = el.closest('.ou-f');
        const hint = box ? box.querySelector('.ou-why') : null;
        if (hint) { hint.textContent = off ? (why || '') : ''; hint.hidden = !off || !why; }
    }

    // ---------- tracking ----------
    // Stability presets: must stay in sync with
    // GreenOnGreen.TRACK_STABILITY_PRESETS (utils/greenongreen.py).
    // match_thresh is a cost limit on (1 - IoU): higher = more lenient.
    const TRACK_PRESETS = {
        low: { track_high_thresh: 0.3, track_low_thresh: 0.15, new_track_thresh: 0.3, track_buffer: 30, match_thresh: 0.7 },
        medium: { track_high_thresh: 0.2, track_low_thresh: 0.05, new_track_thresh: 0.2, track_buffer: 60, match_thresh: 0.8 },
        high: { track_high_thresh: 0.15, track_low_thresh: 0.05, new_track_thresh: 0.15, track_buffer: 90, match_thresh: 0.9 },
    };
    // The preset the OWL's values match, or null (custom)
    function trackPreset(params) {
        const p = params || {};
        return Object.keys(TRACK_PRESETS).find((k) => {
            const t = TRACK_PRESETS[k];
            return ['track_high_thresh', 'track_buffer', 'match_thresh'].every((key) =>
                typeof p[key] === 'number' && Math.abs(p[key] - t[key]) < 0.001);
        }) || null;
    }

    // ---------- camera sizes ----------
    // The Camera page offers the same sizes as the settings file editor
    // (config.js), smallest first.
    const RESOLUTIONS = ((typeof CONFIG_FIELD_DEFS !== 'undefined' && CONFIG_FIELD_DEFS.Camera &&
        CONFIG_FIELD_DEFS.Camera._resolution && CONFIG_FIELD_DEFS.Camera._resolution.options) || ['728x544', '1456x1088'])
        .slice().sort((a, b) => parseInt(a, 10) - parseInt(b, 10) || parseInt(a.split('x')[1], 10) - parseInt(b.split('x')[1], 10));
    function resolutionKey(w, h) {
        return w && h ? String(parseInt(w, 10)) + 'x' + String(parseInt(h, 10)) : '';
    }

    // ---------- AI model on every OWL ----------
    // owls: [{name, current_model, available_models}] (connected only).
    // null when they all run the same model; otherwise who runs what and
    // the models every OWL has, to offer "use it on all".
    function modelMismatch(owls) {
        const list = owls || [];
        if (list.length < 2) return null;
        const byModel = {};
        list.forEach((o) => {
            const m = o.current_model || '';
            (byModel[m] = byModel[m] || []).push(o.name);
        });
        if (Object.keys(byModel).length < 2) return null;
        const common = Object.keys(byModel).filter((m) => m && list.every((o) => (o.available_models || []).indexOf(m) !== -1));
        common.sort((a, b) => byModel[b].length - byModel[a].length);
        return { byModel: byModel, common: common };
    }

    // ---------- live view pop-up ----------
    // el: .ou-livepop holding the live view and a [data-close] button.
    function livePop(el, hooks) {
        const h = hooks || {};
        let open = false;
        function show() {
            if (open) return;
            open = true;
            el.hidden = false;
            if (h.onOpen) h.onOpen();
        }
        function hide() {
            if (!open) return;
            open = false;
            el.hidden = true;
            if (h.onClose) h.onClose();
        }
        el.querySelectorAll('[data-close]').forEach((b) => b.addEventListener('click', hide));
        document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && open) hide(); });
        return { open: show, close: hide, isOpen: () => open };
    }

    // ---------- nozzle test ----------
    // A numbered button per nozzle (hold to spray it) and a sequence that
    // fires each nozzle in turn, OWL by OWL. The OWL switches every test
    // off itself when its time runs out.
    // o.owls() -> [{id, name, relays (count or null), busy (spraying)}]
    // o.send(id, relays0based, ms) -> Promise; o.stopSpraying(ids)
    const SEQ_ON_MS = 1000;
    const SEQ_GAP_MS = 250;
    function nozzleTest(el, o) {
        let seq = null;          // {owl, nozzle} while the sequence runs
        let holding = 0;
        let key = '';
        const delay = (ms) => new Promise((r) => setTimeout(r, ms));

        function render() {
            const owls = o.owls();
            const next = JSON.stringify(owls.map((w) => [w.id, w.name, w.relays, w.busy, w.mapping])) + (seq ? 'seq' : '');
            if (holding || next === key) { mark(); return; }
            key = next;
            const busy = owls.filter((w) => w.busy);
            const mapping = busy.filter((w) => w.mapping);
            let html = '';
            if (mapping.length) {
                html += notice('warn', '<b>Map only is on.</b> ' +
                    '<button type="button" class="lnk" data-act="stop">Turn Map only off ›</button>');
            } else if (busy.length) {
                html += notice('warn', '<b>' + esc(busy.length === owls.length ? 'Detection is on.' : busy.map((w) => w.name).join(', ') + ' detecting.') +
                    '</b> Turn it off to test single outputs. <button type="button" class="lnk" data-act="stop">Turn detection off ›</button>');
            }
            html += '<div class="ou-actions"><span class="ou-list-head" style="flex:1">Outputs</span>' +
                (seq ? '<button type="button" class="ou-btn stop slim" data-act="seqstop">Stop sequence</button>'
                     : '<button type="button" class="ou-btn navy slim" data-act="seq"' + (owls.some((w) => w.relays && !w.busy) ? '' : ' disabled') + '>Run sequence</button>') + '</div>';
            if (!owls.length) html += '<p class="ou-hint">No OWLs connected.</p>';
            owls.forEach((w) => {
                html += '<div class="ou-nzrow"><span class="nm">' + esc(w.name) + '</span>';
                if (!w.relays) {
                    html += '<span class="ou-hint">Update this OWL to test outputs one at a time.</span></div>';
                    return;
                }
                html += '<div class="ou-nzgrid">';
                for (let i = 0; i < w.relays; i += 1) {
                    html += '<button type="button" class="ou-nz" data-owl="' + esc(w.id) + '" data-nz="' + i + '"' + (w.busy || seq ? ' disabled' : '') + '>' + (i + 1) + '</button>';
                }
                html += '</div></div>';
            });
            html += '<p class="ou-hint">Hold a number to switch that output on. Run sequence switches each output on for 1 s in turn' +
                (owls.length > 1 ? ', starting with ' + esc(owls[0].name) : '') + '.</p>';
            el.innerHTML = html;
            el.querySelectorAll('[data-nz]').forEach((b) => hold(b, {
                maxMs: 10000,
                start: () => { holding += 1; o.send(b.dataset.owl, [Number(b.dataset.nz)], 10000); },
                stop: () => { holding = Math.max(0, holding - 1); o.send(b.dataset.owl, [], 0); },
            }));
            const act = (name) => el.querySelector('[data-act="' + name + '"]');
            if (act('stop')) act('stop').addEventListener('click', () => o.stopSpraying(busy.map((w) => w.id)));
            if (act('seq')) act('seq').addEventListener('click', runSequence);
            if (act('seqstop')) act('seqstop').addEventListener('click', stopSequence);
            mark();
        }
        function mark() {
            el.querySelectorAll('[data-nz]').forEach((b) => b.classList.toggle('is-on',
                !!seq && seq.owl === b.dataset.owl && seq.nozzle === Number(b.dataset.nz)));
        }
        async function runSequence() {
            const owls = o.owls().filter((w) => w.relays && !w.busy);
            const run = { owl: null, nozzle: -1 };
            seq = run;
            render();
            for (const w of owls) {
                for (let i = 0; i < w.relays; i += 1) {
                    if (seq !== run) return;
                    run.owl = w.id;
                    run.nozzle = i;
                    mark();
                    o.send(w.id, [i], SEQ_ON_MS);
                    await delay(SEQ_ON_MS + SEQ_GAP_MS);
                }
            }
            if (seq === run) { seq = null; render(); }
        }
        function stopSequence() {
            if (seq && seq.owl) o.send(seq.owl, [], 0);
            seq = null;
            render();
        }
        return { render: render, stop: stopSequence };
    }

    // <span data-icon="name"></span> placeholders in the templates
    function fillIcons(root) {
        (root || document).querySelectorAll('[data-icon]').forEach((el) => {
            if (!el.firstChild && ICONS[el.dataset.icon]) el.innerHTML = ICONS[el.dataset.icon];
        });
    }

    window.OwlUI = {
        fillIcons: fillIcons,
        ICONS: ICONS, esc: esc, SEP: SEP, joinSep: joinSep, toast: toast, store: safeStore,
        initNav: initNav, initSettings: initSettings, setBadge: setBadge,
        setSwitch: setSwitch, statCells: statCells, labsHTML: labsHTML, notice: notice,
        fmtGB: fmtGB, fmtBytes: fmtBytes, relTime: relTime, sessionWhen: sessionWhen,
        MODE_LABELS: MODE_LABELS, algoMode: algoMode,
        canRunAI: canRunAI, aiReported: aiReported, isHailo: isHailo, aiRunBadge: aiRunBadge, aiSummary: aiSummary, aiNotice: aiNotice, CHIP_NAMES: CHIP_NAMES,
        modelRows: modelRows, renderAIModels: renderAIModels, toggleClass: toggleClass, chooseClass: chooseClass, chooseMapClass: chooseMapClass,
        confirm: confirmSheet, choose: choiceSheet, prompt: promptSheet,
        askNozzleDistance: askNozzleDistance,
        guardedFetch: guardedFetch, hold: hold, sprayNotice: sprayNotice, isMapping: isMapping, canMap: canMap, mapNotices: mapNotices, renderMapCard: renderMapCard, stepper: stepper, repeatPress: repeatPress, typeNumber: typeNumber,
        paramSteppers: paramSteppers, showParam: showParam, stepOff: stepOff, showModeSettings: showModeSettings,
        TRACK_PRESETS: TRACK_PRESETS, trackPreset: trackPreset,
        livePop: livePop, nozzleTest: nozzleTest, RESOLUTIONS: RESOLUTIONS, resolutionKey: resolutionKey,
        modelMismatch: modelMismatch,
    };
})();
