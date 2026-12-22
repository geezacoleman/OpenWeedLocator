// ============================================
// OWL Central Controller - GPS for the Map tab
// ============================================
// _shell.js starts this when the Map tab opens and stops it when it closes.
// owl_maps.js draws what it reads.

let gpsPollingInterval = null;
const GPS_POLL_MS = 1000;
const GPS_TRAIL_EVERY = 5;       // polls
let gpsPolls = 0;

function startGPSPolling() {
    if (gpsPollingInterval) return;
    gpsPolls = 0;
    pollGPS();
    gpsPollingInterval = setInterval(pollGPS, GPS_POLL_MS);
}

function stopGPSPolling() {
    if (!gpsPollingInterval) return;
    clearInterval(gpsPollingInterval);
    gpsPollingInterval = null;
}

async function pollGPS() {
    try {
        const res = await fetch('/api/gps');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        const conn = data.connection || {};
        const fix = data.fix || {};
        OwlMaps.position(conn.gps_connected && fix.fix_valid ? fix : null,
            !conn.gps_enabled ? 'GPS is off' : conn.gps_connected ? 'Looking for satellites' : 'GPS not connected');
        if (gpsPolls++ % GPS_TRAIL_EVERY === 0) {
            const trail = await fetch('/api/gps/breadcrumbs').then((r) => r.json());
            OwlMaps.trail(trail.coordinates || []);
        }
    } catch (err) {
        OwlMaps.position(null, 'GPS not connected');
    }
}
