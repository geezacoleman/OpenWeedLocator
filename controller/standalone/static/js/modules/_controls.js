/* ==========================================================================
   OWL Dashboard - Controls Module
   Dashboard controls, power, detection, recording, hardware controller
   ========================================================================== */

/**
 * Initialize dashboard controls (power, detection, recording, sensitivity, fan)
 */
function initDashboardControls() {
    // Power button
    const powerBtn = document.getElementById('owlPowerBtn');
    if (powerBtn) {
        powerBtn.addEventListener('click', () => {
            const isOn = powerBtn.getAttribute('aria-pressed') === 'true';
            const fn = isOn ? stopOwl : startOwl;
            fn()
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Power action failed', 'error'));
        });
    }

    // Detection
    const detectBtn = document.getElementById('detectSwitch');
    if (detectBtn) {
        detectBtn.addEventListener('click', () => {
            const isOn = detectBtn.getAttribute('aria-pressed') === 'true';
            const fn = isOn ? stopDetection : startDetection;
            fn()
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Detection action failed', 'error'));
        });
    }

    // Recording
    const recordBtn = document.getElementById('recordSwitch');
    if (recordBtn) {
        recordBtn.addEventListener('click', () => {
            const isOn = recordBtn.getAttribute('aria-pressed') === 'true';
            const fn = isOn ? stopRecording : startRecording;
            fn()
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Recording action failed', 'error'));
        });
    }

    // Tracking
    const trackingBtn = document.getElementById('trackingSwitch');
    if (trackingBtn) {
        trackingBtn.addEventListener('click', () => {
            const isOn = trackingBtn.getAttribute('aria-pressed') === 'true';
            const fn = isOn ? stopTracking : startTracking;
            fn()
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Tracking action failed', 'error'));
        });
    }

    // All Nozzles
    const nozzleBtn = document.getElementById('nozzleSwitch');
    if (nozzleBtn) {
        nozzleBtn.addEventListener('click', () => {
            const isOn = nozzleBtn.getAttribute('aria-pressed') === 'true';
            const fn = isOn ? stopAllNozzles : startAllNozzles;
            fn()
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Output action failed', 'error'));
        });
    }

    // Sensitivity presets — bind static buttons, then fetch dynamic list
    bindSensitivityButtons();
    fetchSensitivityPresets();

    // Fan (Auto / 100)
    const fanBtns = document.querySelectorAll('.seg-btn[data-fan]');
    fanBtns.forEach(btn => {
        btn.addEventListener('click', () => {
            setSegActive(fanBtns, btn);
            const mode = btn.dataset.fan;
            setFanMode(mode)
                .then(() => updateSystemStats())
                .catch(err => showNotification('Error', err.message || 'Failed to set fan mode', 'error'));
        });
    });
}

/**
 * Initialize control buttons with debouncing
 */
function initControlButtons() {
    const buttons = {
        'start-recording': startRecording,
        'stop-recording': stopRecording,
        'start-detection': startDetection,
        'stop-detection': stopDetection
    };

    Object.entries(buttons).forEach(([id, handler]) => {
        const button = document.getElementById(id);
        if (button) {
            button.addEventListener('click', function(e) {
                e.preventDefault();

                if (this.classList.contains('disabled')) return;

                this.classList.add('disabled');
                const originalText = this.textContent;
                this.innerHTML = '<div class="spinner-small"></div>' + originalText;

                handler.call(this);

                setTimeout(() => {
                    this.innerHTML = originalText;
                    this.classList.remove('disabled');
                }, 2000);
            });
        }
    });
}

/* --------------------------------------------------------------------------
   Power Controls
   -------------------------------------------------------------------------- */

function startOwl() {
    const btn = document.getElementById('owlPowerBtn');

    if (btn) {
        btn.classList.add('booting');
        btn.classList.remove('on', 'stopping');
        btn.disabled = true;
    }

    return apiRequest('/api/owl/start', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', data.message || 'OWL service starting...', 'success');
            } else {
                throw new Error(data.error || 'Failed to start OWL service');
            }
        })
        .catch(err => {
            if (btn) {
                btn.classList.remove('booting');
                btn.disabled = false;
            }
            throw err;
        })
        .finally(() => {
            setTimeout(() => {
                if (btn) btn.disabled = false;
            }, 2000);
        });
}

function stopOwl() {
    const btn = document.getElementById('owlPowerBtn');

    if (btn) {
        btn.classList.add('stopping');
        btn.classList.remove('on', 'booting');
        btn.disabled = true;
    }

    return apiRequest('/api/owl/stop', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', data.message || 'OWL service stopping...', 'success');
            } else {
                throw new Error(data.error || 'Failed to stop OWL service');
            }
        })
        .catch(err => {
            if (btn) {
                btn.classList.remove('stopping');
                btn.disabled = false;
            }
            throw err;
        })
        .finally(() => {
            setTimeout(() => {
                if (btn) btn.disabled = false;
            }, 2000);
        });
}

/* --------------------------------------------------------------------------
   Hardware lock check — controller-type-aware
   -------------------------------------------------------------------------- */

/**
 * Check if a specific control is hardware-locked for the current controller type.
 * UTE: only 'recording' is hardware-controlled.
 * Advanced: 'recording', 'detection', 'sensitivity' are hardware-controlled.
 * Returns true if the action should be blocked.
 */
function isHardwareLocked(control) {
    if (!hardwareControllerActive) return false;
    return isControlHardwareLocked(control, controllerType, switchPurpose);
}

/* --------------------------------------------------------------------------
   Detection Controls
   -------------------------------------------------------------------------- */

/* The OWL decides whether a request is followed, so its answer is read back
   before saying it worked. Resolves to '' when `mode` was accepted, or to the
   reason it was not. */
function whyNotStarted(mode) {
    const giveUpAt = Date.now() + 2000;
    const look = () => fetch('/api/system_stats', { cache: 'no-store' })
        .then(r => r.json())
        .then(d => {
            const spray = d && d.spray;
            if (!spray || spray.request === mode) return '';
            if (Date.now() < giveUpAt) return new Promise(done => setTimeout(done, 250)).then(look);
            if (spray.refusal && spray.refusal.request === mode) return spray.refusal.reason_text + '.';
            return window.OwlUI.sprayNotice(d) || spray.reason_text || 'No answer from the OWL. Try again.';
        });
    return look();
}

function startDetection() {
    if (isHardwareLocked('detection')) {
        showNotification(
            'Hardware Priority',
            `Use the detection switch on your ${controllerType.toUpperCase()} controller`,
            'warning'
        );
        return Promise.resolve();
    }

    // Turn off nozzles if active (starting detection overrides blanket mode)
    const nozzleBtn = document.getElementById('nozzleSwitch');
    if (nozzleBtn && nozzleBtn.getAttribute('aria-pressed') === 'true') {
        stopAllNozzles();
    }

    showNotification('Info', 'Starting detection...', 'info');

    return apiRequest('/api/detection/start', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (!data.success) throw new Error(data.error || 'Failed to start detection');
            return whyNotStarted('spot');
        })
        .then(why => {
            if (why) showNotification('Detection is off', why, 'warning');
            else showNotification('Success', 'Detection started', 'success');
            updateSystemStats();
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to start detection', 'error');
        });
}

function stopDetection() {
    if (isHardwareLocked('detection')) {
        showNotification(
            'Hardware Priority',
            `Use the detection switch on your ${controllerType.toUpperCase()} controller`,
            'warning'
        );
        return Promise.resolve();
    }

    showNotification('Info', 'Stopping detection...', 'info');

    return apiRequest('/api/detection/stop', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', data.message || 'Detection stopped', 'success');
                updateSystemStats();
            } else {
                throw new Error(data.message || 'Failed to stop detection');
            }
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to stop detection', 'error');
        });
}

/* --------------------------------------------------------------------------
   Recording Controls
   -------------------------------------------------------------------------- */

function startRecording() {
    if (isHardwareLocked('recording')) {
        showNotification(
            'Hardware Priority',
            `Use the recording switch on your ${controllerType.toUpperCase()} controller`,
            'warning'
        );
        return Promise.resolve();
    }

    // If the OWL silently clamped its configured resolution at startup (Pi 3/4
    // safety limit), surface that mismatch and offer to override + restart.
    // We check the explicit resolution_clamped flag from heartbeat, not the
    // running resolution, because by the time the user sees the dashboard the
    // running resolution IS the clamped value and looks fine.
    if (typeof isClampActive === 'function' &&
        isClampActive({
            allow_high_resolution: lastAllowHighResolution,
            resolution_clamped: lastResolutionClamped
        })) {
        return new Promise(function(resolve) {
            showHighResWarningModal(
                lastRpiVersion,
                lastRequestedResWidth, lastRequestedResHeight,
                lastResWidth, lastResHeight,
                function onCancel() {
                    resolve();
                },
                function onOverride() {
                    apiRequest('/api/camera/set_allow_high_resolution', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({value: true})
                    })
                    .then(function() { return stopOwl(); })
                    .then(function() {
                        setTimeout(function() {
                            startOwl();
                            showNotification('Info',
                                'High-resolution override saved. OWL restarting. Start recording when it is back online.',
                                'info', 8000);
                        }, 1000);
                    })
                    .catch(function(err) {
                        showNotification('Error', err.message || 'Failed to save override', 'error');
                    });
                    resolve();
                }
            );
        });
    }

    // Check resolution before starting recording
    if (typeof isResolutionBelowMax === 'function' && isResolutionBelowMax(lastResWidth, lastResHeight)) {
        return new Promise(function(resolve) {
            showResolutionWarningModal(lastResWidth, lastResHeight,
                function onAccept() {
                    // Persist max resolution (copy-on-write safe) then restart OWL
                    apiRequest('/api/camera/set_max_resolution', { method: 'POST' })
                    .then(function() { return stopOwl(); })
                    .then(function() {
                        setTimeout(function() {
                            startOwl();
                            showNotification('Info',
                                'Resolution changed to ' + OWL_MAX_RES_WIDTH + 'x' + OWL_MAX_RES_HEIGHT +
                                '. OWL restarting. Start recording when it is back online.', 'info', 8000);
                        }, 1000);
                    })
                    .catch(function(err) {
                        showNotification('Error', err.message || 'Failed to change resolution', 'error');
                    });
                    resolve();
                },
                function onContinue() {
                    _doStartRecording();
                    resolve();
                }
            );
        });
    }

    return _doStartRecording();
}

// Record opens "What are you recording?" (_data_collection.js); its Start
// posts /api/collect/start with the metadata, then calls back here.
function _doStartRecording() {
    openRecordForm();
    return Promise.resolve();
}

function onRecordingStarted() {
    showNotification('Success', 'Recording started', 'success');
    updateSystemStats();
    // The OWL re-scans for a USB drive when recording starts and
    // snaps the toggle back off if none is found — surface why.
    setTimeout(checkStorageAfterRecordingStart, 3000);
}

// Keyed off the OWL's published refusal reason — storage_location only says
// where recording WOULD go, not why it was refused, and is stale when setup
// never succeeded (it mislabelled full internal storage as a missing USB drive).
const RECORDING_BLOCKED_NOTICES = {
    no_drive: ['No USB drive',
        'No USB drive found. Insert a drive and press Record again'],
    storage_full: ['Storage full',
        'Internal storage is below the free-space floor. Download or delete sessions, then press Record again'],
    floor_unreachable: ['Storage floor too high',
        'The free-space floor (min_free_gb) is more than this disk can ever have free. Lower it in Advanced Settings to record on this device'],
    storage_error: ['Storage error',
        'Recording storage error. Check the OWL logs (journalctl -u owl)']
};

function checkStorageAfterRecordingStart() {
    apiRequest('/api/system_stats')
        .then(response => response.json())
        .then(stats => {
            if (stats && stats.storage_available === false && !stats.image_sample_enable) {
                const notice = RECORDING_BLOCKED_NOTICES[stats.recording_blocked_reason]
                    || RECORDING_BLOCKED_NOTICES.no_drive;
                showNotification(notice[0], notice[1], 'error', 8000);
                updateSystemStats();
            }
        })
        .catch(() => {});
}

function stopRecording() {
    if (isHardwareLocked('recording')) {
        showNotification(
            'Hardware Priority',
            `Use the recording switch on your ${controllerType.toUpperCase()} controller`,
            'warning'
        );
        return Promise.resolve();
    }

    showNotification('Info', 'Stopping recording...', 'info');

    return apiRequest('/api/collect/stop', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', 'Recording stopped', 'success');
                updateSystemStats();
            } else {
                throw new Error(data.error || data.message || 'Failed to stop recording');
            }
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to stop recording', 'error');
        });
}

/* --------------------------------------------------------------------------
   Tracking Controls
   -------------------------------------------------------------------------- */

function startTracking() {
    showNotification('Info', 'Enabling tracking...', 'info');

    return apiRequest('/api/tracking/set', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ value: true })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', 'Tracking enabled', 'success', 2000);
                updateSystemStats();
            } else {
                throw new Error(data.message || 'Failed to enable tracking');
            }
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to enable tracking', 'error');
        });
}

function stopTracking() {
    showNotification('Info', 'Disabling tracking...', 'info');

    return apiRequest('/api/tracking/set', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ value: false })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', 'Tracking disabled', 'success', 2000);
                updateSystemStats();
            } else {
                throw new Error(data.message || 'Failed to disable tracking');
            }
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to disable tracking', 'error');
        });
}

/* --------------------------------------------------------------------------
   Tracking values (stability preset or one key): applied live and saved
   -------------------------------------------------------------------------- */

function setTrackParams(params, label) {
    return apiRequest('/api/config/section', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ section: 'Tracking', params: params })
    })
        .then(function(response) { return response.json(); })
        .then(function(data) {
            if (!data.success) throw new Error(data.error || 'Could not change tracking');
            if (label) showNotification('Tracking', label, 'success', 2000);
            updateSystemStats();
        })
        .catch(function(error) {
            showNotification('Error', error.message || 'Could not change tracking', 'error');
        });
}

/* --------------------------------------------------------------------------
   All Nozzles Controls
   -------------------------------------------------------------------------- */

function startAllNozzles() {
    showNotification('Info', 'Turning all outputs on...', 'info');

    return apiRequest('/api/nozzles/all-on', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (!data.success) throw new Error(data.error || 'Could not turn outputs on');
            return whyNotStarted('blanket');
        })
        .then(why => {
            if (why) showNotification('Outputs are off', why, 'warning');
            else showNotification('Warning', 'All outputs on, detection off', 'warning');
            updateSystemStats();
        })
        .catch(error => {
            showNotification('Error', error.message || 'Could not turn outputs on', 'error');
        });
}

function stopAllNozzles() {
    showNotification('Info', 'Turning all outputs off...', 'info');

    return apiRequest('/api/nozzles/all-off', { method: 'POST' })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', 'All outputs off', 'success');
                updateSystemStats();
            } else {
                throw new Error(data.message || 'Could not turn outputs off');
            }
        })
        .catch(error => {
            showNotification('Error', error.message || 'Could not turn outputs off', 'error');
        });
}

/* --------------------------------------------------------------------------
   Map only: detection for the map, every output off
   -------------------------------------------------------------------------- */

function setMapOnly(on) {
    return apiRequest('/api/map-only', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ on: on })
    })
        .then(response => response.json())
        .then(data => {
            if (!data.success) throw new Error(data.error || 'Could not change Map only');
            return on ? whyNotStarted('map') : '';
        })
        .then(why => {
            if (why) showNotification('Map only did not start', why, 'warning');
            else showNotification('Map only', on ? 'Mapping. All outputs are off' : 'Map only is off', 'success');
            updateSystemStats();
        })
        .catch(error => {
            showNotification('Error', error.message || 'Could not change Map only', 'error');
        });
}

/* --------------------------------------------------------------------------
   Sensitivity & Fan Controls
   -------------------------------------------------------------------------- */

function setSegActive(nodeList, activeBtn) {
    nodeList.forEach(b => b.classList.toggle('active', b === activeBtn));
}

// The sensitivity buttons drive whichever detection mode is active:
// Colour -> GoB preset, Painted -> lut_sensitivity, AI -> model confidence
// (lower = sprays more), Hybrid -> GoB preset + confidence together. When
// the value was fine-tuned on the config tab and matches no level, no
// button is highlighted (custom).
const lutSensitivityLevels = { low: 30, medium: 50, high: 70 };
const LUT_LEVEL_TOLERANCE = 2;
const confidenceLevels = { low: 0.65, medium: 0.50, high: 0.35 };
const CONFIDENCE_TOLERANCE = 0.02;
const BUILTIN_SENSITIVITY_NAMES = ['low', 'medium', 'high'];
const sensitivityModeCaptions = {
    gob: 'Sensitivity',
    lut: 'Painted sensitivity',
    gog: 'AI sensitivity',
    hybrid: 'Colour + AI sensitivity'
};

function sensitivityMode() {
    return (typeof currentPipelineMode !== 'undefined') ? currentPipelineMode : 'gob';
}

function updateSensitivityModeCaption() {
    const el = document.getElementById('sensitivityModeCaption');
    if (el) el.textContent = sensitivityModeCaptions[sensitivityMode()] || 'Sensitivity';
    updateSensitivityButtonsForMode();
}

/* Custom-named GoB presets only exist on the colour axis — grey them out
   (visible, not hidden) when Painted or AI mode is active. */
function updateSensitivityButtonsForMode() {
    const mode = sensitivityMode();
    const gobAxis = (mode === 'gob' || mode === 'hybrid');
    document.querySelectorAll('.seg-btn[data-sens]').forEach(btn => {
        const isBuiltin = BUILTIN_SENSITIVITY_NAMES.includes(btn.dataset.sens);
        const disable = !isBuiltin && !gobAxis;
        btn.classList.toggle('disabled', disable);
        btn.title = disable ? 'Colour mode preset' : '';
    });
}

/* Map polled stats to the level the buttons should highlight for the
   active mode; null = highlight nothing (custom value). */
function sensitivityLevelFromStats(data) {
    const mode = sensitivityMode();
    if (mode === 'lut') {
        const v = parseFloat(data.lut_sensitivity);
        if (isNaN(v)) return null;
        for (const L of BUILTIN_SENSITIVITY_NAMES) {
            if (Math.abs(v - lutSensitivityLevels[L]) <= LUT_LEVEL_TOLERANCE) return L;
        }
        return null;
    }
    if (mode === 'gog' || mode === 'hybrid') {
        const c = parseFloat(data.confidence);
        if (isNaN(c)) return null;
        let match = null;
        for (const L of BUILTIN_SENSITIVITY_NAMES) {
            if (Math.abs(c - confidenceLevels[L]) <= CONFIDENCE_TOLERANCE) { match = L; break; }
        }
        if (mode === 'gog') return match;
        // Hybrid: the GoB preset and confidence must agree on a level
        const preset = normalizeSensitivity(data);
        return (match && preset === match) ? match : null;
    }
    return normalizeSensitivity(data);
}

function syncSensitivityFromStats(data) {
    updateSensitivityModeCaption();
    // Don't overwrite a level that was just tapped (5s cooldown)
    if (typeof lastSliderSendTime !== 'undefined'
            && (Date.now() - lastSliderSendTime) < 5000) return;
    const level = sensitivityLevelFromStats(data);
    document.querySelectorAll('.seg-btn[data-sens]').forEach(b => {
        b.classList.toggle('active', b.dataset.sens === level);
    });
}

function bindSensitivityButtons() {
    const container = document.getElementById('sensitivity-buttons');
    if (!container) return;
    container.querySelectorAll('.seg-btn[data-sens]').forEach(btn => {
        btn.addEventListener('click', () => {
            if (btn.classList.contains('disabled')) return;
            const allBtns = container.querySelectorAll('.seg-btn[data-sens]');
            setSegActive(allBtns, btn);
            setSensitivity(btn.dataset.sens);
        });
    });
}

function fetchSensitivityPresets() {
    apiRequest('/api/sensitivity/presets')
        .then(r => r.json())
        .then(data => {
            if (!data.success) return;
            renderSensitivityButtons(data.presets || [], data.active || 'medium');
        })
        .catch(() => {}); // Silently fall back to static buttons
}

function renderSensitivityButtons(presets, active) {
    const container = document.getElementById('sensitivity-buttons');
    if (!container) return;
    if (!presets.length) return; // Keep static buttons

    container.innerHTML = '';
    // Builtin labels
    const builtinLabels = { low: 'Low', medium: 'Medium', high: 'High' };

    // Builtins first, then custom
    const builtins = presets.filter(p => p.is_builtin);
    const custom = presets.filter(p => !p.is_builtin);
    const ordered = [...builtins, ...custom];

    // Adjust segmented class for button count
    container.className = 'ou-seg';

    ordered.forEach(preset => {
        const btn = document.createElement('button');
        btn.className = 'seg-btn';
        if (preset.name === active) btn.classList.add('active');
        btn.dataset.sens = preset.name;
        btn.textContent = builtinLabels[preset.name] || preset.name;
        btn.addEventListener('click', () => {
            if (btn.classList.contains('disabled')) return;
            const allBtns = container.querySelectorAll('.seg-btn[data-sens]');
            setSegActive(allBtns, btn);
            setSensitivity(preset.name);
        });
        container.appendChild(btn);
    });
    updateSensitivityButtonsForMode();
}

function setSensitivity(level) {
    const mode = sensitivityMode();
    const isBuiltin = BUILTIN_SENSITIVITY_NAMES.includes(level);

    // Snap-back guard: don't let the next stats polls undo the tap
    if (typeof lastSliderSendTime !== 'undefined') lastSliderSendTime = Date.now();

    if (mode === 'lut' && isBuiltin) {
        // Same path as the config-tab slider so both stay in step
        const lutVal = lutSensitivityLevels[level];
        if (typeof configParams !== 'undefined' && configParams.lut_sensitivity) {
            configParams.lut_sensitivity.value = lutVal;
            if (typeof updateSlider === 'function') updateSlider('lut_sensitivity');
        }
        if (typeof sendSliderUpdate === 'function') sendSliderUpdate('lut_sensitivity', lutVal);
        return Promise.resolve();
    }

    if ((mode === 'gog' || mode === 'hybrid') && isBuiltin) {
        const confPct = confidenceLevels[level] * 100;
        if (typeof configParams !== 'undefined' && configParams.confidence) {
            configParams.confidence.value = confPct;
            if (typeof updateSlider === 'function') updateSlider('confidence');
        }
        if (typeof sendSliderUpdate === 'function') sendSliderUpdate('confidence', confPct);
        if (mode === 'gog') return Promise.resolve();
        // Hybrid falls through: the GoB preset applies too
    }

    return apiRequest('/api/sensitivity/set', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ level: level })
    })
        .then(r => r.json())
        .then(d => {
            if (!d.success) throw new Error(d.error || 'Failed to set sensitivity');
            showNotification('Success', d.message || 'Sensitivity set', 'success', 2000);
            updateSystemStats();
        })
        .catch(err => {
            showNotification('Error', err.message || 'Failed to set sensitivity', 'error');
            throw err;
        });
}

function setFanMode(mode) {
    return apiRequest('/api/fan/set', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ mode: mode })
    })
        .then(r => r.json())
        .then(d => {
            if (!d.success) throw new Error(d.error || 'Failed to set fan mode');
            showNotification('Success', d.message || 'Fan mode toggled', 'success', 2000);
            updateSystemStats();
        })
        .catch(err => {
            showNotification('Error', err.message || 'Failed to set fan mode', 'error');
            throw err;
        });
}

/* --------------------------------------------------------------------------
   Frame Download
   -------------------------------------------------------------------------- */

function downloadFrame() {
    showNotification('Info', 'Downloading current frame...', 'info');

    const streamImg = document.getElementById('stream-img');
    if (!streamImg || !streamImg.src) {
        showNotification('Error', 'No video stream available', 'error');
        return;
    }

    apiRequest('/api/download_frame', { method: 'POST' })
        .then(response => response.blob())
        .then(blob => {
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.style.display = 'none';
            a.href = url;
            const timestamp = new Date().toISOString().replace(/[:.]/g, '-');
            a.download = `owl_frame_${timestamp}.jpg`;
            document.body.appendChild(a);
            a.click();
            window.URL.revokeObjectURL(url);
            document.body.removeChild(a);
            showNotification('Success', 'Frame downloaded successfully', 'success');
        })
        .catch(error => {
            showNotification('Error', error.message || 'Failed to download frame', 'error');
        });
}

/* --------------------------------------------------------------------------
   Hardware Controller
   -------------------------------------------------------------------------- */

function initHardwareControllerCheck() {
    checkHardwareControllerStatus();
    setInterval(checkHardwareControllerStatus, 30000);
}

function checkHardwareControllerStatus() {
    apiRequest('/api/controller_config')
        .then(response => response.json())
        .then(data => {
            const wasActive = hardwareControllerActive;
            hardwareControllerActive = data.hardware_active;
            controllerType = data.controller_type;
            switchPurpose = data.switch_purpose || 'recording';

            updateHardwareLockUI();

            if (wasActive !== hardwareControllerActive) {
                if (hardwareControllerActive) {
                    showNotification(
                        'Hardware Controller',
                        `${controllerType.toUpperCase()} controller active - use physical switches for control`,
                        'info',
                        8000
                    );
                } else {
                    showNotification(
                        'Web Control',
                        'Hardware controller not active - web controls available',
                        'info',
                        5000
                    );
                }
            }
        })
        .catch(error => {
            hardwareControllerActive = false;
            controllerType = 'none';
            switchPurpose = 'recording';
            updateHardwareLockUI();
        });
}

function updateHardwareLockUI() {
    // Clear all locks first
    document.querySelectorAll('.hardware-locked').forEach(el => {
        el.classList.remove('hardware-locked');
    });
    document.querySelectorAll('.lock-icon').forEach(el => el.remove());

    // Hardware notice
    const notice = document.querySelector('.hardware-notice');
    if (notice) {
        notice.style.display = hardwareControllerActive ? 'flex' : 'none';
    }

    // Show/hide switch purpose toggle (only for Ute)
    var switchPurposeIndicator = document.getElementById('switchPurposeIndicator');
    if (switchPurposeIndicator) {
        switchPurposeIndicator.style.display = (controllerType === 'ute') ? '' : 'none';
        syncSwitchPurposeToggle();
    }

    if (!hardwareControllerActive) return;

    // Controller-type-selective locking:
    // UTE: lock only the switch matching switch_purpose (recording OR detection)
    // Advanced: recording, detection, sensitivity
    // Fan, tracking, track stability, nozzles: NEVER locked
    // Spraying is never locked (the OWL arbitrates with its switch).
    if (controllerType === 'ute') {
        if (switchPurpose !== 'detection') lockSwitch('recordSwitch');
    } else if (controllerType === 'advanced') {
        lockSwitch('recordSwitch');
        lockSegmented('sensitivity-buttons');
    }
}

function lockSwitch(switchId) {
    const sw = document.getElementById(switchId);
    if (!sw) return;
    sw.classList.add('hardware-locked');
    const stateSpan = sw.querySelector('.switch-state');
    if (stateSpan && !stateSpan.querySelector('.lock-icon')) {
        addLockIcon(stateSpan);
    }
}

function lockSegmented(segId) {
    const seg = document.getElementById(segId);
    if (!seg) return;
    seg.classList.add('hardware-locked');
    const tile = seg.closest('.control-tile');
    if (tile) tile.classList.add('hardware-locked');
}

function addLockIcon(element) {
    // Uses shared createLockIconHTML() from hardware.js
    // SVG is a static trusted string, not user input
    var wrapper = document.createElement('div');
    wrapper.innerHTML = createLockIconHTML(); // eslint-disable-line no-unsanitized/property
    element.insertBefore(wrapper.firstChild, element.firstChild);
}

function removeLockIcon(element) {
    const lockIcon = element.querySelector('.lock-icon');
    if (lockIcon) lockIcon.remove();
}

/* --------------------------------------------------------------------------
   Switch Purpose Toggle (Ute controller: recording vs detection)
   -------------------------------------------------------------------------- */

function initSwitchPurposeToggle() {
    var container = document.getElementById('switch-purpose-buttons');
    if (!container) return;
    container.querySelectorAll('.seg-btn[data-purpose]').forEach(function(btn) {
        btn.addEventListener('click', function() {
            var newPurpose = btn.dataset.purpose;
            if (newPurpose === switchPurpose) return;

            // Immediately highlight the clicked button
            var allBtns = container.querySelectorAll('.seg-btn[data-purpose]');
            setSegActive(allBtns, btn);

            // Show restart confirmation
            showConfigConfirmModal(
                'Restart required',
                'Changing switch purpose requires an OWL restart. Restart now?'
            ).then(function(confirmed) {
                if (confirmed) {
                    setSwitchPurpose(newPurpose);
                } else {
                    // Revert button highlight
                    syncSwitchPurposeToggle();
                }
            });
        });
    });
}

function setSwitchPurpose(purpose) {
    apiRequest('/api/controller/switch_purpose', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ purpose: purpose })
    })
        .then(function(r) { return r.json(); })
        .then(function(d) {
            if (!d.success) throw new Error(d.error || 'Failed to set switch purpose');
            switchPurpose = purpose;
            updateHardwareLockUI();
            // Restart OWL
            stopOwl().then(function() {
                setTimeout(function() {
                    startOwl();
                    showNotification('Switch Purpose',
                        'Switch set to ' + purpose + '. OWL restarting...', 'info', 6000);
                }, 1000);
            });
        })
        .catch(function(err) {
            showNotification('Error', err.message || 'Failed to set switch purpose', 'error');
            syncSwitchPurposeToggle();
        });
}

function syncSwitchPurposeToggle() {
    var container = document.getElementById('switch-purpose-buttons');
    if (!container) return;
    container.querySelectorAll('.seg-btn[data-purpose]').forEach(function(btn) {
        btn.classList.toggle('active', btn.dataset.purpose === switchPurpose);
    });
}

/* --------------------------------------------------------------------------
   Pipeline Mode Selector
   -------------------------------------------------------------------------- */

let lastGoBAlgorithm = 'exhsv';
let pendingMode = null;
let pendingModeTimestamp = 0;
// Active mode — the sensitivity buttons read this to know which axis they drive
let currentPipelineMode = 'gob';

function setPipelineMode(mode) {
    var btn = document.querySelector('.mode-btn[data-mode="' + mode + '"]');
    if (!btn || btn.classList.contains('disabled') || btn.classList.contains('loading')) return;

    if (mode === 'lut') {
        // Painted mode activates via profile apply (a profile must exist);
        // with none saved, reveal the panel so Paint weeds is reachable.
        if (btn.classList.contains('no-profiles')) {
            showNotification('Info', 'No painted profiles yet. Use Paint weeds to create one', 'info', 4000);
        }
        if (typeof activateLutMode === 'function') activateLutMode();
        return;
    }
    if (typeof clearLutPanelForced === 'function') clearLutPanelForced();

    var algorithm;
    if (mode === 'gob') {
        algorithm = lastGoBAlgorithm;
    } else if (mode === 'gog') {
        algorithm = 'gog';
    } else if (mode === 'hybrid') {
        algorithm = 'gog-hybrid';
    } else {
        return;
    }

    pendingMode = mode;
    pendingModeTimestamp = Date.now();
    btn.classList.add('loading');

    apiRequest('/api/algorithm/set', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ algorithm: algorithm })
    })
        .then(r => r.json())
        .then(data => {
            if (data.success) {
                showNotification('Success', 'Algorithm set to ' + algorithm, 'success', 2000);
            } else {
                showNotification('Error', data.error || 'Failed to set algorithm', 'error');
                btn.classList.remove('loading');
                pendingMode = null;
            }
        })
        .catch(err => {
            showNotification('Error', err.message || 'Failed to set algorithm', 'error');
            btn.classList.remove('loading');
            pendingMode = null;
        });
}

function updatePipelineModeUI(algorithm) {
    // Don't overwrite UI while mode change is in-flight (max 10s cooldown)
    if (pendingMode && (Date.now() - pendingModeTimestamp < 10000)) return;
    pendingMode = null;

    var mode;
    if (algorithm === 'gog') {
        mode = 'gog';
    } else if (algorithm === 'gog-hybrid') {
        mode = 'hybrid';
    } else if (algorithm === 'lut') {
        mode = 'lut';   // never remember 'lut' as a GoB algorithm
    } else {
        mode = 'gob';
        if (algorithm) lastGoBAlgorithm = algorithm;
    }

    // A locally-forced Painted panel (no profile applied yet) keeps its button lit
    if (mode === 'gob' && typeof isLutPanelForced === 'function' && isLutPanelForced()) {
        mode = 'lut';
    }

    document.querySelectorAll('.mode-btn[data-mode]').forEach(function(btn) {
        btn.classList.remove('active', 'loading');
        if (btn.dataset.mode === mode) {
            btn.classList.add('active');
        }
    });

    currentPipelineMode = mode;
    if (typeof updateSensitivityModeCaption === 'function') {
        updateSensitivityModeCaption();
    }
}

// AI and Hybrid get an amber dot (not a disabled grey) when this OWL can't
// run them; tapping one then explains why (_shell.js renderDetectNotice).
function updateModeAvailability(canRun) {
    // querySelectorAll: keep every copy of the mode selector in sync
    document.querySelectorAll(
        '.mode-btn[data-mode="gog"], .mode-btn[data-mode="hybrid"]'
    ).forEach(function(btn) {
        btn.classList.toggle('blocked', !canRun);
        btn.title = canRun ? '' : 'AI can not run on this OWL yet';
    });
}

function updatePaintedChipHint(hasProfiles) {
    document.querySelectorAll('.mode-btn[data-mode="lut"]').forEach(function(btn) {
        btn.classList.toggle('no-profiles', !hasProfiles);
        btn.title = hasProfiles ? '' : 'No painted profiles yet. Opens the paint panel';
    });
}

/* Algorithm errors, faults and speed warnings are drawn as notices on
   Field by _shell.js from the polled stats. */

/* --------------------------------------------------------------------------
   Preview (Dashboard inline stream)
   -------------------------------------------------------------------------- */

function initPreview() {
    // The live view on Field is always on while Field is open (_shell.js)
    const fullscreenBtn = document.getElementById('fullscreenBtn');
    if (fullscreenBtn) fullscreenBtn.addEventListener('click', toggleFullscreen);
    const downloadBtn = document.getElementById('downloadFrame');
    if (downloadBtn) downloadBtn.addEventListener('click', downloadFrame);
}

function toggleFullscreen() {
    const container = document.getElementById('previewContainer');
    if (!container) return;

    if (!document.fullscreenElement) {
        container.requestFullscreen().catch(function(err) {
            console.error('Error entering fullscreen:', err);
        });
    } else {
        document.exitFullscreen();
    }
}

/* --------------------------------------------------------------------------
   GPS Functions (browser geolocation for image tagging)
   -------------------------------------------------------------------------- */

function initGPS() {
    const container = document.getElementById('gps-buttons');
    if (!container) return;
    container.querySelectorAll('.seg-btn[data-gps]').forEach(btn => {
        btn.addEventListener('click', () => setGPS(btn.dataset.gps === 'on'));
    });
}

function setGPS(enabled) {
    const container = document.getElementById('gps-buttons');
    if (container) {
        container.querySelectorAll('.seg-btn[data-gps]').forEach(b => {
            b.classList.toggle('active', (b.dataset.gps === 'on') === enabled);
            b.classList.toggle('on', (b.dataset.gps === 'on') === enabled);
        });
    }
    if (enabled) startGPS();
    else stopGPS();
}

function startGPS() {
    if (!navigator.geolocation) {
        showNotification('GPS Error', 'Geolocation not supported', 'error');
        return;
    }

    isGpsEnabled = true;

    gpsWatchId = navigator.geolocation.watchPosition(
        handleGPSSuccess,
        handleGPSError,
        { enableHighAccuracy: true, timeout: 10000, maximumAge: 5000 }
    );

    updateGPSIndicator();
}

function stopGPS() {
    isGpsEnabled = false;

    if (gpsWatchId !== null) {
        navigator.geolocation.clearWatch(gpsWatchId);
        gpsWatchId = null;
    }

    gpsData = null;
    updateGPSIndicator();
}

function handleGPSSuccess(position) {
    gpsData = {
        latitude: position.coords.latitude,
        longitude: position.coords.longitude,
        accuracy: position.coords.accuracy,
        speed: position.coords.speed,
        heading: position.coords.heading,
        timestamp: position.timestamp,
        source: 'browser'
    };

    updateGPSIndicator();

    // Send to server for image tagging
    apiRequest('/api/update_gps', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(gpsData)
    }).catch(function() {});
}

function handleGPSError(error) {
    updateGPSIndicator();
}

function updateGPSIndicator() {
    var indicator = document.getElementById('gpsIndicator');
    var statusText = document.getElementById('gpsStatusText');
    if (!indicator) return;

    if (!isGpsEnabled || !gpsData) {
        indicator.classList.remove('gps-active', 'gps-good', 'gps-medium', 'gps-poor');
        indicator.classList.add('gps-off');
        if (statusText) statusText.textContent = isGpsEnabled ? 'Looking for a position' : 'Off';
        return;
    }

    indicator.classList.remove('gps-off');
    indicator.classList.add('gps-active');

    // Accuracy class
    indicator.classList.remove('gps-good', 'gps-medium', 'gps-poor');
    if (gpsData.accuracy <= 10) {
        indicator.classList.add('gps-good');
    } else if (gpsData.accuracy <= 30) {
        indicator.classList.add('gps-medium');
    } else {
        indicator.classList.add('gps-poor');
    }

    if (statusText) {
        statusText.textContent = '\u00B1' + Math.round(gpsData.accuracy) + 'm';
    }
}

