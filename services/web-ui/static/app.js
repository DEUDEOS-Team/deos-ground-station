// DEOS Ground Station Client Application
let ws = null;
let pingStartTime = 0;
let registryData = null;
const trackedSubscriptions = new Map();
const pendingUnsubscribes = new Map();

const KNOWN_NODES = [
    { id: 0x03, name: "Main STM32", type: "Physical (VCU/Router)", state: "UNKNOWN", lastSeen: null },
    { id: 0x10, name: "Traction ECU", type: "Physical ECU", state: "UNKNOWN", lastSeen: null },
    { id: 0x11, name: "Steering ECU", type: "Physical ECU", state: "UNKNOWN", lastSeen: null },
    { id: 0x12, name: "Brake ECU", type: "Physical ECU", state: "UNKNOWN", lastSeen: null },
    { id: 0x13, name: "IMU", type: "Sensor Node", state: "UNKNOWN", lastSeen: null },
    { id: 0x20, name: "BMS Main (HV)", type: "Hosted (Daly Proxy)", state: "UNKNOWN", lastSeen: null },
    { id: 0x21, name: "BMS Aux (LV)", type: "Hosted (Daly Proxy)", state: "UNKNOWN", lastSeen: null },
    { id: 0x30, name: "BMS Gateway", type: "Physical Gateway", state: "UNKNOWN", lastSeen: null },
    { id: 0x04, name: "ROS 2 Bridge", type: "Virtual Bridge", state: "UNKNOWN", lastSeen: null },
];

const NODE_OFFLINE_TIMEOUT_MS = 30000;
const nodeLastSeenMs = {};

// === Phase 1: AMOLED Shell, Accent, Sidebar & Shortcuts ===
const VIEW_ORDER = ["overview", "powertrain", "imu", "bms", "diag", "lighting", "subs", "config", "logs"];
const VALID_ACCENTS = ["cyan", "amber", "green"];

function initShellUI() {
    let savedAccent = "cyan";
    let savedCollapsed = false;
    let savedView = "overview";
    try {
        savedAccent = localStorage.getItem("deos_accent_preset") || "cyan";
        savedCollapsed = localStorage.getItem("deos_sidebar_collapsed") === "true";
        savedView = localStorage.getItem("deos_active_view") || "overview";
    } catch (e) {}

    setAccentPreset(VALID_ACCENTS.includes(savedAccent) ? savedAccent : "cyan", false);
    applySidebarState(savedCollapsed);
    switchView(VIEW_ORDER.includes(savedView) ? savedView : "overview", false);

    document.addEventListener("keydown", (e) => {
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        const target = e.target;
        if (
            target &&
            (target.tagName === "INPUT" ||
                target.tagName === "TEXTAREA" ||
                target.tagName === "SELECT" ||
                target.isContentEditable)
        ) {
            return;
        }
        if (document.querySelector(".modal.show")) return;

        const idx = parseInt(e.key, 10);
        if (idx >= 1 && idx <= VIEW_ORDER.length && String(idx) === e.key) {
            switchView(VIEW_ORDER[idx - 1]);
        }
    });
}

function setAccentPreset(preset, persist = true) {
    if (!VALID_ACCENTS.includes(preset)) return;
    document.documentElement.dataset.accent = preset;
    document.querySelectorAll("[data-accent-btn]").forEach(btn => {
        btn.classList.toggle("active", btn.getAttribute("data-accent-btn") === preset);
    });
    if (persist) {
        try {
            localStorage.setItem("deos_accent_preset", preset);
        } catch (e) {}
    }
}

function applySidebarState(collapsed) {
    const sidebar = document.getElementById("appSidebar");
    const toggleBtn = document.getElementById("sidebarToggleBtn");
    if (sidebar) {
        sidebar.classList.toggle("collapsed", Boolean(collapsed));
    }
    if (toggleBtn) {
        toggleBtn.setAttribute("aria-expanded", String(!collapsed));
        toggleBtn.title = collapsed ? "Expand sidebar" : "Collapse sidebar";
        toggleBtn.innerHTML = collapsed
            ? '<i class="fa-solid fa-angles-right"></i>'
            : '<i class="fa-solid fa-angles-left"></i>';
    }
}

function toggleSidebar() {
    const sidebar = document.getElementById("appSidebar");
    if (!sidebar) return;
    const nextCollapsed = !sidebar.classList.contains("collapsed");
    applySidebarState(nextCollapsed);
    try {
        localStorage.setItem("deos_sidebar_collapsed", String(nextCollapsed));
    } catch (e) {}
}

function switchView(viewId, persist = true) {
    if (!VIEW_ORDER.includes(viewId)) return;
    document.querySelectorAll(".view-pane").forEach(pane => {
        pane.classList.toggle("active", pane.id === viewId);
    });
    document.querySelectorAll(".sidebar-nav-btn[data-view]").forEach(btn => {
        const isActive = btn.getAttribute("data-view") === viewId;
        btn.classList.toggle("active", isActive);
        btn.setAttribute("aria-selected", String(isActive));
    });
    if (persist) {
        try {
            localStorage.setItem("deos_active_view", viewId);
        } catch (e) {}
    }
}

function updateTopHudVehicleState(stateName) {
    const badge = document.getElementById("vehicleStateBadge");
    if (!badge) return;
    const label = String(stateName || "UNKNOWN");
    badge.innerText = label;
    badge.className = `badge ${getStateBadgeClass(label)} hud-pill-value`;
    const upper = label.toUpperCase();
    if (upper === "FAULT") {
        setAlarmFrame(true);
    } else if (["STANDBY", "READY", "ACTIVE", "SAFE"].includes(upper) && !estopAlarmTimer) {
        setAlarmFrame(false);
    }
}

function updateTopHudVehicleMode(modeName) {
    const badge = document.getElementById("vehicleModeBadge");
    if (!badge) return;
    badge.innerText = String(modeName || "--");
}

// === Phase 2: Micro-Animations, TX/RX HUD, ARQ Feedback & Safe E-Stop ===
const ledTimers = { tx: null, rx: null };
const rxPacketTimestamps = [];
const arqPendingMeta = {};
let estopArmed = false;
let estopArmTimer = null;
let estopAlarmTimer = null;
let pktRateInterval = null;

function isReducedMotionEnabled() {
    if (document.documentElement.dataset.reducedMotion === "true") return true;
    return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function applyReducedMotion(enabled) {
    const isReduced = Boolean(enabled);
    if (isReduced) {
        document.documentElement.dataset.reducedMotion = "true";
    } else {
        delete document.documentElement.dataset.reducedMotion;
    }
    const btn = document.getElementById("reducedMotionBtn");
    if (btn) {
        btn.classList.toggle("active", isReduced);
        btn.setAttribute("aria-pressed", String(isReduced));
        btn.title = isReduced ? "Reduced Motion: ON (click to enable animations)" : "Toggle Reduced Motion";
        btn.innerHTML = isReduced
            ? '<i class="fa-solid fa-ban"></i>'
            : '<i class="fa-solid fa-person-running"></i>';
    }
}

function toggleReducedMotion() {
    const next = document.documentElement.dataset.reducedMotion !== "true";
    applyReducedMotion(next);
    try {
        localStorage.setItem("deos_reduced_motion", String(next));
    } catch (e) {}
}

function initMicroInteractions() {
    let savedReduced = false;
    try {
        savedReduced = localStorage.getItem("deos_reduced_motion") === "true";
    } catch (e) {}
    applyReducedMotion(savedReduced);

    if (pktRateInterval) clearInterval(pktRateInterval);
    pktRateInterval = setInterval(refreshPktRate, 250);
}

function pulseTrafficLed(dir) {
    const id = dir === "tx" ? "hudTxLed" : "hudRxLed";
    const led = document.getElementById(id);
    if (!led) return;
    led.classList.add("lit");
    if (ledTimers[dir]) clearTimeout(ledTimers[dir]);
    ledTimers[dir] = setTimeout(() => {
        led.classList.remove("lit");
        ledTimers[dir] = null;
    }, 150);
}

function recordRxPacket() {
    rxPacketTimestamps.push(performance.now());
    refreshPktRate();
}

function refreshPktRate() {
    const now = performance.now();
    const cutoff = now - 1000;
    while (rxPacketTimestamps.length > 0 && rxPacketTimestamps[0] < cutoff) {
        rxPacketTimestamps.shift();
    }
    const el = document.getElementById("hudPktRate");
    if (el) {
        el.innerText = `${rxPacketTimestamps.length} pkt/s`;
    }
}

function flashMetric(elOrId) {
    if (isReducedMotionEnabled()) return;
    const el = typeof elOrId === "string" ? document.getElementById(elOrId) : elOrId;
    if (!el) return;
    const target = el.closest(".metric-box") || el;
    target.classList.add("metric-flash");
    if (target._flashTimer) clearTimeout(target._flashTimer);
    target._flashTimer = setTimeout(() => {
        target.classList.remove("metric-flash");
        target._flashTimer = null;
    }, 250);
}

function setMetricText(id, nextText) {
    const el = document.getElementById(id);
    if (!el) return;
    const formatted = String(nextText);
    if (el.innerText !== formatted) {
        el.innerText = formatted;
        flashMetric(el);
    }
}

function setArqHudBadge(stateClass, label, iconClass = "fa-wave-square") {
    const badge = document.getElementById("hudArqBadge");
    if (!badge) return;
    badge.className = `hud-arq-pill ${stateClass} tabular-nums`;
    badge.innerHTML = `<i class="fa-solid ${iconClass} me-1"></i>${escapeHtml(label)}`;
}

function pruneStaleArqMeta() {
    const now = performance.now();
    Object.keys(arqPendingMeta).forEach(crc => {
        if (now - arqPendingMeta[crc].sentAt > 30000) {
            delete arqPendingMeta[crc];
        }
    });
}

function updateArqHud(data) {
    if (!data || !data.status) return;
    pruneStaleArqMeta();
    const status = data.status;
    const crc = data.crc || "";
    const cmdName = data.frame_info?.command_name || "";

    if (status === "SENT_AWAITING_ACK") {
        pulseTrafficLed("tx");
        if (crc) {
            arqPendingMeta[crc] = { sentAt: performance.now(), cmdName };
        }
        setArqHudBadge("arq-sent", cmdName ? `SENT ${cmdName}...` : "SENT...", "fa-paper-plane");
    } else if (status === "SENT_NO_ACK_REQUIRED") {
        pulseTrafficLed("tx");
        setArqHudBadge("arq-sent", cmdName ? `TX ${cmdName}` : "TX (No-ACK)", "fa-paper-plane");
    } else if (status === "RETRYING") {
        pulseTrafficLed("tx");
        const meta = crc ? arqPendingMeta[crc] : null;
        const attempt = data.attempt || "?";
        setArqHudBadge(
            "arq-retrying",
            `RETRY #${attempt}${meta?.cmdName ? ` ${meta.cmdName}` : ""}`,
            "fa-rotate"
        );
    } else if (status === "ACKED") {
        pulseTrafficLed("rx");
        const meta = crc ? arqPendingMeta[crc] : null;
        let label = "ACKED";
        if (meta) {
            const rtt = Math.max(0, Math.round(performance.now() - meta.sentAt));
            label = meta.cmdName ? `ACKED ${meta.cmdName} ${rtt}ms` : `ACKED ${rtt}ms`;
            delete arqPendingMeta[crc];
        }
        setArqHudBadge("arq-acked", label, "fa-check");
    } else if (status === "TIMEOUT") {
        const meta = crc ? arqPendingMeta[crc] : null;
        if (crc) delete arqPendingMeta[crc];
        setArqHudBadge("arq-error", meta?.cmdName ? `TIMEOUT ${meta.cmdName}` : "TIMEOUT", "fa-clock");
        showToast("ARQ Timeout", `No ACK received for ${meta?.cmdName || crc || "command"}`, "danger");
    } else if (status === "ERROR_NO_HARDWARE") {
        setArqHudBadge("arq-error", "NO HARDWARE", "fa-triangle-exclamation");
    }
}

function disarmEStopButton() {
    estopArmed = false;
    if (estopArmTimer) {
        clearTimeout(estopArmTimer);
        estopArmTimer = null;
    }
    const btn = document.getElementById("estopBtn");
    if (btn) {
        btn.classList.remove("armed");
        btn.innerHTML = '<i class="fa-solid fa-triangle-exclamation me-1"></i> EMERGENCY STOP';
    }
}

function setAlarmFrame(active, autoClearMs = 0) {
    if (estopAlarmTimer) {
        clearTimeout(estopAlarmTimer);
        estopAlarmTimer = null;
    }
    document.body.classList.toggle("alarm-active", Boolean(active));
    if (active && autoClearMs > 0) {
        estopAlarmTimer = setTimeout(() => {
            estopAlarmTimer = null;
            const stateBadge = document.getElementById("vehicleStateBadge");
            if (!stateBadge || stateBadge.innerText.trim().toUpperCase() !== "FAULT") {
                document.body.classList.remove("alarm-active");
            }
        }, autoClearMs);
    }
}

// === Phase 4: Powertrain Controls, Sparklines, Steering SVG & Segmented Controls ===
const nodeLatestState = {};
const nodeLatestMode = {};
const TRAC_SPARKLINE_WINDOW_MS = 30000;
const tracHistory = { speed: [], current: [] };
let latestTracSpeed = 0;

function syncSegmentedControls() {
    const targetSelect = document.getElementById("stateTargetNodeSelect");
    const rawTarget = targetSelect ? parseInt(targetSelect.value, 10) : 0x03;
    const lookupNode = rawTarget === 0xFF ? 0x03 : rawTarget;

    const activeState = String(nodeLatestState[lookupNode] || "").toUpperCase();
    document.querySelectorAll("#stateSegmented .segmented-btn").forEach(btn => {
        btn.classList.toggle("active", btn.getAttribute("data-state") === activeState);
    });

    const activeMode = String(nodeLatestMode[lookupNode] || "").toUpperCase();
    document.querySelectorAll("#modeSegmented .segmented-btn").forEach(btn => {
        btn.classList.toggle("active", btn.getAttribute("data-mode") === activeMode);
    });
}

function pushSparklineSample(arr, value, windowMs = TRAC_SPARKLINE_WINDOW_MS) {
    const num = Number(value);
    if (!Number.isFinite(num)) return;
    const now = Date.now();
    arr.push({ t: now, v: num });
    const cutoff = now - windowMs;
    while (arr.length > 0 && arr[0].t < cutoff) {
        arr.shift();
    }
}

function renderSparklineSvg(svgId, seriesList, windowMs = TRAC_SPARKLINE_WINDOW_MS) {
    const svg = document.getElementById(svgId);
    if (!svg) return;
    const width = 280;
    const height = 56;
    const padY = 5;
    const now = Date.now();
    const minT = now - windowMs;

    const allValues = [];
    seriesList.forEach(s => {
        const cutoff = minT;
        while (s.data.length > 0 && s.data[0].t < cutoff) {
            s.data.shift();
        }
        s.data.forEach(pt => allValues.push(pt.v));
    });

    if (allValues.length === 0) {
        svg.innerHTML = `<line x1="0" y1="${height - padY}" x2="${width}" y2="${height - padY}" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3 3" />`;
        return;
    }

    const parts = [
        `<line x1="0" y1="${height / 2}" x2="${width}" y2="${height / 2}" stroke="rgba(255,255,255,0.06)" stroke-dasharray="3 3" />`
    ];

    seriesList.forEach(s => {
        if (!s.data.length) return;
        const vals = s.data.map(pt => pt.v);
        let minV = s.min !== undefined ? s.min : Math.min(...vals);
        let maxV = s.max !== undefined ? s.max : Math.max(...vals);
        if (Math.abs(maxV - minV) < 1e-6) {
            minV -= 1;
            maxV += 1;
        }
        const spanV = maxV - minV;
        const points = s.data.map(pt => {
            const x = Math.max(0, Math.min(width, ((pt.t - minT) / windowMs) * width));
            const y = height - padY - ((pt.v - minV) / spanV) * (height - padY * 2);
            return `${x.toFixed(1)},${y.toFixed(1)}`;
        });
        if (points.length === 1) {
            const [px, py] = points[0].split(",");
            parts.push(`<circle cx="${px}" cy="${py}" r="2.5" fill="${s.color}" />`);
        } else {
            parts.push(
                `<polyline fill="none" stroke="${s.color}" stroke-width="${s.width || 1.8}" stroke-linejoin="round" stroke-linecap="round" points="${points.join(" ")}" />`
            );
        }
    });

    svg.innerHTML = parts.join("");
}

function updateTractionCompareBar(currentSpeed, targetSpeed) {
    const maxScale = 15;
    const curVal = Number.isFinite(Number(currentSpeed)) ? Math.max(0, Number(currentSpeed)) : 0;
    const tgtVal = Number.isFinite(Number(targetSpeed)) ? Math.max(0, Number(targetSpeed)) : 0;

    const curBar = document.getElementById("tracSpeedCurrentBar");
    const tgtMarker = document.getElementById("tracSpeedTargetMarker");
    const tgtReadout = document.getElementById("tracTargetReadout");

    if (curBar) curBar.style.width = `${Math.min(100, (curVal / maxScale) * 100).toFixed(1)}%`;
    if (tgtMarker) tgtMarker.style.left = `${Math.min(100, (tgtVal / maxScale) * 100).toFixed(1)}%`;
    if (tgtReadout) tgtReadout.innerText = `Target: ${tgtVal.toFixed(1)} m/s`;
}

function syncSpeedControl(val, source = "slider") {
    const num = parseFloat(val);
    if (!Number.isFinite(num)) return;
    const clamped = Math.max(0, Math.min(15, num));
    const slider = document.getElementById("targetSpeedSlider");
    const input = document.getElementById("targetSpeedInput");
    if (source !== "slider" && slider) slider.value = String(clamped);
    if (source !== "input" && input) input.value = clamped.toFixed(1);

    document.querySelectorAll("#speedPresetRow .preset-btn").forEach(btn => {
        const pv = parseFloat(btn.getAttribute("data-speed"));
        btn.classList.toggle("active", Math.abs(pv - clamped) < 0.05);
    });
    updateTractionCompareBar(latestTracSpeed, clamped);
}

function setSpeedPreset(val) {
    syncSpeedControl(val, "preset");
}

function syncAngleControl(val, source = "slider") {
    const num = parseFloat(val);
    if (!Number.isFinite(num)) return;
    const clamped = Math.max(-28, Math.min(28, num));
    const slider = document.getElementById("targetAngleSlider");
    const input = document.getElementById("targetAngleInput");
    if (source !== "slider" && slider) slider.value = String(clamped);
    if (source !== "input" && input) input.value = clamped.toFixed(1);
}

function centerSteeringAngle() {
    syncAngleControl(0, "preset");
    sendSetAngle();
}

function updateSteeringVisual(angleDeg, isTracking) {
    const num = Number.isFinite(Number(angleDeg)) ? Number(angleDeg) : 0;
    const wheelAngle = Math.max(-35, Math.min(35, num));
    const leftTire = document.getElementById("svgSteerWheelL");
    const rightTire = document.getElementById("svgSteerWheelR");
    const steerWheel = document.getElementById("svgSteeringWheel");
    const label = document.getElementById("svgSteerAngleLabel");
    const badge = document.getElementById("strTrackingBadge");

    if (leftTire) leftTire.style.transform = `rotate(${wheelAngle}deg)`;
    if (rightTire) rightTire.style.transform = `rotate(${wheelAngle}deg)`;
    if (steerWheel) steerWheel.style.transform = `rotate(${wheelAngle * 4}deg)`;
    if (label) label.textContent = `${num.toFixed(2)}°`;
    if (badge) {
        if (isTracking) {
            badge.className = "badge bg-success";
            badge.innerText = "TRACKING";
        } else {
            badge.className = "badge bg-secondary";
            badge.innerText = "IDLE";
        }
    }
}

function updateBrakeDemandBar(pct) {
    const clamped = Number.isFinite(Number(pct)) ? Math.max(0, Math.min(100, Number(pct))) : 0;
    const bar = document.getElementById("brkDemandBar");
    const lbl = document.getElementById("brkDemandLabel");
    if (bar) bar.style.width = `${clamped.toFixed(0)}%`;
    if (lbl) lbl.innerText = `${clamped.toFixed(0)} %`;
}

function syncBrakeDemandControl(val, source = "slider") {
    const num = parseFloat(val);
    if (!Number.isFinite(num)) return;
    const clamped = Math.max(0, Math.min(100, num));
    const slider = document.getElementById("targetDemandSlider");
    const input = document.getElementById("targetDemandInput");
    if (source !== "slider" && slider) slider.value = String(clamped);
    if (source !== "input" && input) input.value = String(Math.round(clamped));

    document.querySelectorAll("#brakePresetRow .preset-btn").forEach(btn => {
        const pv = parseFloat(btn.getAttribute("data-brake"));
        btn.classList.toggle("active", Math.abs(pv - clamped) < 0.5);
    });
    updateBrakeDemandBar(clamped);
}

function setBrakeDemandPreset(val) {
    syncBrakeDemandControl(val, "preset");
}

function updateEpbButtons(parkBrakeState) {
    const btnEngage = document.getElementById("btnEpbEngage");
    const btnRelease = document.getElementById("btnEpbRelease");
    if (!btnEngage || !btnRelease) return;
    btnEngage.classList.toggle("epb-active-engaged", parkBrakeState === 1);
    btnRelease.classList.toggle("epb-active-released", parkBrakeState === 0);
}

function initPowertrainControls() {
    const speedInput = document.getElementById("targetSpeedInput");
    if (speedInput) syncSpeedControl(speedInput.value, "init");
    const angleInput = document.getElementById("targetAngleInput");
    if (angleInput) syncAngleControl(angleInput.value, "init");
    const brakeInput = document.getElementById("targetDemandInput");
    if (brakeInput) syncBrakeDemandControl(brakeInput.value, "init");
    updateSteeringVisual(0, false);
    renderSparklineSvg("tracSparklineSvg", [
        { data: tracHistory.speed, color: "var(--deos-accent)" },
        { data: tracHistory.current, color: "#ff9f1c" },
    ]);
    syncSegmentedControls();
}

// === Phase 5: Independent IMU & Sensors Workspace (0x13) ===
const IMU_SPARKLINE_WINDOW_MS = 30000;
const IMU_STALE_TIMEOUT_MS = 5000;
const imuHistory = {
    ax: [], ay: [], az: [],
    gx: [], gy: [], gz: [],
    mx: [], my: [], mz: [],
};
const imuPacketTimestamps = [];
let imuLastPacketMs = 0;
let imuStaleInterval = null;

function openImuInSubscriptionEngine() {
    switchView("subs");
    const targetNode = document.getElementById("subTargetNode");
    const serviceSel = document.getElementById("subServiceSelect");
    const intervalInput = document.getElementById("subIntervalInput");
    if (targetNode) targetNode.value = "19";
    if (serviceSel) serviceSel.value = "7";
    updateSubCommandOptions();
    const cmdSel = document.getElementById("subCommandSelect");
    if (cmdSel) cmdSel.value = "1";
    if (intervalInput) intervalInput.value = "100";
    showToast(
        "Subscription Engine Ready",
        "Pre-filled 0x13 IMU → SENSORS (0x07) / IMU_DATA (0x01). Review and click SEND SUBSCRIBE to start.",
        "info"
    );
}

function updateImuHorizon(ax, ay, az) {
    const x = Number.isFinite(Number(ax)) ? Number(ax) : 0;
    const y = Number.isFinite(Number(ay)) ? Number(ay) : 0;
    const z = Number.isFinite(Number(az)) ? Number(az) : 0;
    const mag = Math.hypot(x, y, z);
    const magG = mag / 9.80665;
    const rollDeg = mag > 0.01 ? (Math.atan2(y, z) * 180) / Math.PI : 0;
    const pitchDeg = mag > 0.01 ? (Math.atan2(-x, Math.hypot(y, z)) * 180) / Math.PI : 0;

    const horizon = document.getElementById("svgHorizonGroup");
    if (horizon) {
        const clampedPitch = Math.max(-45, Math.min(45, pitchDeg));
        horizon.style.transform = `rotate(${(-rollDeg).toFixed(1)}deg) translateY(${(clampedPitch * 1.1).toFixed(1)}px)`;
    }
    setMetricText("imuPitchVal", `${pitchDeg.toFixed(1)}°`);
    setMetricText("imuRollVal", `${rollDeg.toFixed(1)}°`);
    setMetricText("imuAccelMagVal", mag.toFixed(2));
    setMetricText("imuAccelMagGVal", magG.toFixed(2));
}

function refreshImuStreamMeta() {
    const nowPerf = performance.now();
    const cutoff = nowPerf - 2000;
    while (imuPacketTimestamps.length > 0 && imuPacketTimestamps[0] < cutoff) {
        imuPacketTimestamps.shift();
    }
    const rateEl = document.getElementById("imuRateVal");
    if (rateEl) {
        rateEl.innerText = `${(imuPacketTimestamps.length / 2.0).toFixed(1)} Hz`;
    }

    const isLive = imuLastPacketMs > 0 && Date.now() - imuLastPacketMs <= IMU_STALE_TIMEOUT_MS;
    const badge = document.getElementById("imuStreamBadge");
    const banner = document.getElementById("imuEmptyBanner");
    if (badge) {
        badge.className = isLive ? "badge bg-success" : "badge bg-secondary";
        badge.innerText = isLive ? "LIVE" : "NO STREAM";
    }
    if (banner) {
        banner.classList.toggle("d-none", isLive);
    }
}

function updateImuTelemetry(data) {
    if (!data) return;
    imuLastPacketMs = Date.now();
    imuPacketTimestamps.push(performance.now());

    const seqEl = document.getElementById("imuSeqVal");
    const seenEl = document.getElementById("imuLastSeenVal");
    if (seqEl) seqEl.innerText = `Seq: ${data.sequence !== undefined ? data.sequence : "--"}`;
    if (seenEl) seenEl.innerText = new Date(imuLastPacketMs).toLocaleTimeString();

    const a = data.accel_mps2 || {};
    const g = data.gyro_deg_s || {};
    const m = data.mag_ut || {};

    if (a.x !== undefined) setMetricText("imuAccelX", Number(a.x).toFixed(2));
    if (a.y !== undefined) setMetricText("imuAccelY", Number(a.y).toFixed(2));
    if (a.z !== undefined) setMetricText("imuAccelZ", Number(a.z).toFixed(2));
    if (g.x !== undefined) setMetricText("imuGyroX", Number(g.x).toFixed(2));
    if (g.y !== undefined) setMetricText("imuGyroY", Number(g.y).toFixed(2));
    if (g.z !== undefined) setMetricText("imuGyroZ", Number(g.z).toFixed(2));
    if (m.x !== undefined) setMetricText("imuMagX", Number(m.x).toFixed(1));
    if (m.y !== undefined) setMetricText("imuMagY", Number(m.y).toFixed(1));
    if (m.z !== undefined) setMetricText("imuMagZ", Number(m.z).toFixed(1));

    if (a.x !== undefined || a.y !== undefined || a.z !== undefined) {
        updateImuHorizon(a.x, a.y, a.z);
    }

    pushSparklineSample(imuHistory.ax, a.x, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.ay, a.y, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.az, a.z, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.gx, g.x, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.gy, g.y, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.gz, g.z, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.mx, m.x, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.my, m.y, IMU_SPARKLINE_WINDOW_MS);
    pushSparklineSample(imuHistory.mz, m.z, IMU_SPARKLINE_WINDOW_MS);

    renderSparklineSvg("imuAccelSparkline", [
        { data: imuHistory.ax, color: "#00e5ff" },
        { data: imuHistory.ay, color: "#3fb950" },
        { data: imuHistory.az, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);
    renderSparklineSvg("imuGyroSparkline", [
        { data: imuHistory.gx, color: "#00e5ff" },
        { data: imuHistory.gy, color: "#3fb950" },
        { data: imuHistory.gz, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);
    renderSparklineSvg("imuMagSparkline", [
        { data: imuHistory.mx, color: "#00e5ff" },
        { data: imuHistory.my, color: "#3fb950" },
        { data: imuHistory.mz, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);

    refreshImuStreamMeta();
}

function initImuWorkspace() {
    renderSparklineSvg("imuAccelSparkline", [
        { data: imuHistory.ax, color: "#00e5ff" },
        { data: imuHistory.ay, color: "#3fb950" },
        { data: imuHistory.az, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);
    renderSparklineSvg("imuGyroSparkline", [
        { data: imuHistory.gx, color: "#00e5ff" },
        { data: imuHistory.gy, color: "#3fb950" },
        { data: imuHistory.gz, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);
    renderSparklineSvg("imuMagSparkline", [
        { data: imuHistory.mx, color: "#00e5ff" },
        { data: imuHistory.my, color: "#3fb950" },
        { data: imuHistory.mz, color: "#ff9f1c" },
    ], IMU_SPARKLINE_WINDOW_MS);
    if (imuStaleInterval) clearInterval(imuStaleInterval);
    imuStaleInterval = setInterval(refreshImuStreamMeta, 1000);
    refreshImuStreamMeta();
}

// === Phase 6: BMS ΔV Imbalance, Sparklines & Cell Heatmap Grid ===
const BMS_SPARKLINE_WINDOW_MS = 30000;
const bmsHistory = {
    bmsMain: { volt: [], curr: [] },
    bmsAux: { volt: [], curr: [] },
};
const bmsCellState = {};
let bmsCellViewMode = "grid";

function updateBmsDeltaV(prefix, minCellV, maxCellV) {
    const box = document.getElementById(`${prefix}DeltaBox`);
    const valEl = document.getElementById(`${prefix}DeltaV`);
    if (!box || !valEl) return;
    if (!Number.isFinite(Number(minCellV)) || !Number.isFinite(Number(maxCellV))) return;
    const deltaMv = Math.max(0, Math.round((Number(maxCellV) - Number(minCellV)) * 1000));
    setMetricText(valEl.id, `${deltaMv} mV`);
    box.classList.remove("delta-ok", "delta-warn", "delta-danger");
    if (deltaMv < 30) {
        box.classList.add("delta-ok");
    } else if (deltaMv <= 80) {
        box.classList.add("delta-warn");
    } else {
        box.classList.add("delta-danger");
    }
}

function updateBmsSparkline(prefix, volt, curr) {
    const hist = bmsHistory[prefix];
    if (!hist) return;
    if (volt !== undefined) pushSparklineSample(hist.volt, volt, BMS_SPARKLINE_WINDOW_MS);
    if (curr !== undefined) pushSparklineSample(hist.curr, curr, BMS_SPARKLINE_WINDOW_MS);
    renderSparklineSvg(`${prefix}Sparkline`, [
        { data: hist.volt, color: "var(--deos-accent)" },
        { data: hist.curr, color: "#ff9f1c" },
    ], BMS_SPARKLINE_WINDOW_MS);
}

function getCellVoltageClass(v) {
    if (!Number.isFinite(v)) return "";
    if (v < 3.2) return "cell-v-low";
    if (v < 3.45) return "cell-v-warn";
    if (v <= 4.1) return "cell-v-ok";
    if (v <= 4.2) return "cell-v-high";
    return "cell-v-over";
}

function setBmsCellViewMode(mode) {
    bmsCellViewMode = mode === "table" ? "table" : "grid";
    const gridView = document.getElementById("bmsCellGridView");
    const tableView = document.getElementById("bmsCellTableView");
    const btnGrid = document.getElementById("btnCellViewGrid");
    const btnTable = document.getElementById("btnCellViewTable");
    if (gridView) gridView.classList.toggle("d-none", bmsCellViewMode !== "grid");
    if (tableView) tableView.classList.toggle("d-none", bmsCellViewMode !== "table");
    if (btnGrid) btnGrid.classList.toggle("active", bmsCellViewMode === "grid");
    if (btnTable) btnTable.classList.toggle("active", bmsCellViewMode === "table");
}

function renderBmsCellGrid() {
    const grid = document.getElementById("cellVoltagesGrid");
    if (!grid) return;
    const entries = Object.values(bmsCellState).sort((a, b) => a.index - b.index);
    if (entries.length === 0) {
        grid.innerHTML = '<div class="cell-grid-empty">No cell data streamed yet. Click "Stream All Lists" to request.</div>';
        return;
    }

    const validVolts = entries.map(e => e.voltage_v).filter(v => Number.isFinite(v));
    const minV = validVolts.length > 0 ? Math.min(...validVolts) : null;

    grid.innerHTML = entries.map(cell => {
        const hasV = Number.isFinite(cell.voltage_v);
        const tierClass = hasV ? getCellVoltageClass(cell.voltage_v) : "";
        const balClass = cell.balancing ? "cell-balancing" : "";
        const idxLabel = `#${String(cell.index).padStart(2, "0")}`;
        const vLabel = hasV ? `${cell.voltage_v.toFixed(3)} V` : "--";
        const deltaHint = hasV && minV !== null ? ` | +${Math.round((cell.voltage_v - minV) * 1000)} mV vs min` : "";
        const tooltip = `Cell ${idxLabel}: ${vLabel}${deltaHint} | Balancing: ${cell.balancing ? "ACTIVE" : "INACTIVE"}`;
        const balIcon = cell.balancing ? '<i class="fa-solid fa-bolt cell-bal-icon" title="Balancing Active"></i>' : "";

        return `
            <div class="cell-tile ${tierClass} ${balClass}" title="${escapeHtml(tooltip)}">
                <div class="cell-tile-head"><span>${idxLabel}</span>${balIcon}</div>
                <div class="cell-tile-volt">${vLabel}</div>
            </div>
        `;
    }).join("");
}

function initBmsWorkspace() {
    renderSparklineSvg("bmsMainSparkline", [
        { data: bmsHistory.bmsMain.volt, color: "var(--deos-accent)" },
        { data: bmsHistory.bmsMain.curr, color: "#ff9f1c" },
    ], BMS_SPARKLINE_WINDOW_MS);
    renderSparklineSvg("bmsAuxSparkline", [
        { data: bmsHistory.bmsAux.volt, color: "var(--deos-accent)" },
        { data: bmsHistory.bmsAux.curr, color: "#ff9f1c" },
    ], BMS_SPARKLINE_WINDOW_MS);
    setBmsCellViewMode("grid");
}

// === Phase 7: Centralized Subscription Engine ===
function formatHexByte(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return "--";
    return `0x${(n & 0xFF).toString(16).padStart(2, "0").toUpperCase()}`;
}

function resolveNodeLabel(nodeId, fallbackName = null) {
    if (fallbackName) return fallbackName;
    const known = KNOWN_NODES.find(n => n.id === nodeId);
    if (known) return known.name;
    const regNode = registryData?.nodes?.find(n => n.id === nodeId);
    if (regNode) return regNode.name;
    if (nodeId === 0x02) return "GCS";
    if (nodeId === 0xF0) return "DIAG_TOOL";
    return formatHexByte(nodeId);
}

function resolveServiceName(serviceId) {
    const regSrv = registryData?.services?.find(s => s.id === serviceId);
    return regSrv ? regSrv.name : formatHexByte(serviceId);
}

function resolveCommandName(serviceId, commandId) {
    const srvName = resolveServiceName(serviceId);
    const cmds = registryData?.commands?.[srvName];
    const match = Array.isArray(cmds) ? cmds.find(c => c.id === commandId) : null;
    return match ? match.name : formatHexByte(commandId);
}

function upsertSubscriptionFromResponse(data) {
    if (!data || data.result_code !== 0) return;
    if (typeof data.source !== "number") return;
    if (data.target_service === undefined || data.target_command === undefined) return;

    const owner = typeof data.destination === "number" ? data.destination : 0x02;
    const producer = data.source;
    const service = Number(data.target_service);
    const command = Number(data.target_command);
    const key = `${owner}:${producer}:${service}:${command}`;

    trackedSubscriptions.set(key, {
        key,
        owner,
        ownerName: owner === 0x02 ? "GCS" : resolveNodeLabel(owner, data.destination_name),
        producer,
        producerName: resolveNodeLabel(producer, data.source_name),
        service,
        command,
        interval: data.actual_interval_ms,
        lastRenewedMs: Date.now(),
        isLocalGcs: owner === 0x02,
    });
    renderSubscriptions();
}

function recordPendingUnsubscribe(owner, producer, service, command, sequence = null) {
    if (typeof owner !== "number" || typeof producer !== "number") return;
    if (service === undefined || command === undefined) return;
    const target = { service: Number(service), command: Number(command), ts: Date.now() };
    if (typeof sequence === "number") {
        pendingUnsubscribes.set(`${owner}:${producer}:seq:${sequence}`, target);
    }
    pendingUnsubscribes.set(`${owner}:${producer}:latest`, target);
}

function handleUnsubscribeResponseEvent(data) {
    if (!data || data.result_code !== 0 || typeof data.source !== "number") return;
    const owner = typeof data.destination === "number" ? data.destination : 0x02;
    const producer = data.source;

    let match = null;
    if (typeof data.sequence === "number") {
        const seqKey = `${owner}:${producer}:seq:${data.sequence}`;
        if (pendingUnsubscribes.has(seqKey)) {
            match = pendingUnsubscribes.get(seqKey);
            pendingUnsubscribes.delete(seqKey);
        }
    }
    const latestKey = `${owner}:${producer}:latest`;
    if (!match && pendingUnsubscribes.has(latestKey)) {
        match = pendingUnsubscribes.get(latestKey);
        pendingUnsubscribes.delete(latestKey);
    }

    if (match) {
        trackedSubscriptions.delete(`${owner}:${producer}:${match.service}:${match.command}`);
    } else {
        const matchingKeys = [];
        trackedSubscriptions.forEach((sub, k) => {
            if (sub.owner === owner && sub.producer === producer) {
                matchingKeys.push(k);
            }
        });
        if (matchingKeys.length === 1) {
            trackedSubscriptions.delete(matchingKeys[0]);
        }
    }
    renderSubscriptions();
}

function observeBusSubscriptionEvent(data) {
    if (!data || !data.type) return;
    if (data.type === "subscribe_response") {
        upsertSubscriptionFromResponse(data);
    } else if (data.type === "unsubscribe_request") {
        recordPendingUnsubscribe(
            data.source,
            data.destination,
            data.target_service,
            data.target_command,
            data.sequence
        );
    } else if (data.type === "unsubscribe_response") {
        handleUnsubscribeResponseEvent(data);
    }
}

// Initialize on page load
document.addEventListener("DOMContentLoaded", () => {
    initShellUI();
    initMicroInteractions();
    initPowertrainControls();
    initImuWorkspace();
    initBmsWorkspace();
    updateTraceMeta();
    initNodesTable();
    initWebSocket();
    loadRegistry();
    fetchHardwareStatus();
    fetchNodesStatus();
    setInterval(checkStaleNodes, 5000);
});

async function fetchHardwareStatus() {
    try {
        const res = await fetch("/api/hardware/status");
        if (res.ok) {
            const data = await res.json();
            if (data && data.connected !== undefined) {
                updateHardwareStatusBadge(data);
            }
        }
    } catch (e) {
        console.warn("Failed fetching initial hardware status:", e);
    }
}

async function fetchNodesStatus() {
    try {
        const res = await fetch("/api/nodes/status");
        if (res.ok) {
            const data = await res.json();
            if (data && Array.isArray(data.nodes)) {
                applyNodesSnapshot(data.nodes);
            }
        }
    } catch (e) {
        console.warn("Failed fetching initial node presence:", e);
    }
}

function initNodesTable() {
    const tbody = document.getElementById("nodesTableBody");
    tbody.innerHTML = "";
    KNOWN_NODES.forEach(n => {
        const row = document.createElement("tr");
        row.id = `node-row-${n.id}`;
        row.innerHTML = `
            <td><span class="status-pill offline" id="pill-node-${n.id}"></span><span id="statustext-node-${n.id}" class="text-light fw-medium">OFFLINE</span></td>
            <td><code class="text-info">0x${n.id.toString(16).padStart(2, "0").toUpperCase()}</code></td>
            <td class="text-white"><strong>${n.name}</strong></td>
            <td><span class="badge bg-dark border border-secondary">${n.type}</span></td>
            <td id="state-node-${n.id}"><span class="badge bg-secondary">UNKNOWN</span></td>
            <td id="seen-node-${n.id}" class="text-secondary small">Never</td>
            <td>
                <button class="btn btn-sm btn-outline-info" onclick="quickPing(${n.id})">Ping</button>
            </td>
        `;
        tbody.appendChild(row);
    });
}

function initWebSocket() {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${protocol}//${window.location.host}/ws`;
    const badge = document.getElementById("wsStatusBadge");

    ws = new WebSocket(wsUrl);

    ws.onopen = () => {
        badge.className = "badge badge-status-online px-3 py-2 me-3";
        badge.innerHTML = '<i class="fa-solid fa-circle-check me-1"></i> WebSocket: Connected';
        logPacket("system/ws", { status: "CONNECTED" });
    };

    ws.onclose = () => {
        badge.className = "badge badge-status-offline px-3 py-2 me-3";
        badge.innerHTML = '<i class="fa-solid fa-circle-xmark me-1"></i> WebSocket: Disconnected (reconnecting...)';
        setTimeout(initWebSocket, 2000);
    };

    ws.onerror = (err) => {
        console.error("WebSocket error:", err);
    };

    ws.onmessage = (event) => {
        try {
            const msg = JSON.parse(event.data);
            handleIncomingEvent(msg.topic, msg.data);
        } catch (e) {
            console.error("Failed to parse WS message:", e, event.data);
        }
    };
}

async function loadRegistry() {
    try {
        const res = await fetch("/api/registry");
        registryData = await res.json();
        updateSubCommandOptions();
        updateParameterList();
        renderSubscriptions();
    } catch (e) {
        console.error("Failed loading registry:", e);
    }
}

let lastLoggedHwStatus = null;
let latestHardwareStatus = null;
let serialPortModalInstance = null;

function handleIncomingEvent(topic, data) {
    // 0. HARDWARE STATUS (Deduplicate periodic heartbeats in trace console)
    if (topic === "telemetry/hardware") {
        updateHardwareStatusBadge(data);
        const hwStateKey = `${Boolean(data.connected)}_${data.mode || ""}_${data.port || ""}`;
        if (hwStateKey !== lastLoggedHwStatus) {
            lastLoggedHwStatus = hwStateKey;
            logPacket(topic, data);
        }
        return;
    }

    if (topic === "bus/trace") {
        pulseTrafficLed("rx");
        recordRxPacket();
        observeBusSubscriptionEvent(data);
        logPacket(topic, data);
        return;
    }

    if (topic === "system/nodes_snapshot") {
        if (Array.isArray(data)) {
            applyNodesSnapshot(data);
        }
        return;
    }

    // Auto-detect: If any vehicle telemetry packet arrives over LoRa, transceiver is undeniably connected!
    if (topic.startsWith("telemetry/")) {
        const badge = document.getElementById("hwStatusBadge");
        if (badge && !badge.classList.contains("badge-status-online") && latestHardwareStatus?.mode !== "MOCK") {
            const activePort = latestHardwareStatus?.port || latestHardwareStatus?.selected_port || null;
            updateHardwareStatusBadge({
                ...(latestHardwareStatus || {}),
                connected: true,
                port: activePort,
                mode: "HARDWARE",
                available_ports: latestHardwareStatus?.available_ports || [],
            });
            lastLoggedHwStatus = `true_HARDWARE_${activePort || ""}`;
        }
        if (data && typeof data.source === "number") {
            markNodeSeen(data.source);
        }
    }

    // 0.1 COMMAND STATUS (ARQ & Hardware Errors)
    if (topic === "command/status") {
        updateArqHud(data);
        logPacket(topic, data);
        if (data.status === "ERROR_NO_HARDWARE") {
            const resBox = document.getElementById("pingResultBox");
            if (resBox) {
                resBox.className = "mt-3 p-2 rounded bg-black border border-danger text-center small text-danger";
                resBox.innerHTML = `<i class="fa-solid fa-triangle-exclamation me-1"></i> ${data.error || "LoRa USB transceiver disconnected!"}`;
            }
        }
    }

    // 1. SYSTEM
    else if (topic === "telemetry/system") {
        if (data.type === "heartbeat") {
            updateNodeHeartbeat(data.source, data.state_name || data.state);
        } else if (data.type === "state_response") {
            updateNodeHeartbeat(data.source, data.state_name || data.state);
        } else if (data.type === "pong") {
            const rtt = Date.now() - pingStartTime;
            const resBox = document.getElementById("pingResultBox");
            const srcHex = data.source.toString(16).padStart(2, "0").toUpperCase();
            resBox.className = "mt-3 p-2 rounded bg-black border border-success text-center small text-success";
            resBox.innerHTML = `<i class="fa-solid fa-check me-1"></i> PONG from 0x${srcHex} | Ping ID: ${data.ping_id} | RTT: ${rtt} ms`;
        } else if (data.type === "node_info") {
            const resBox = document.getElementById("pingResultBox");
            resBox.className = "mt-3 p-2 rounded bg-black border border-info text-start small text-info";
            resBox.innerHTML = `
                <div><strong>Node Info (0x${data.node_id.toString(16).toUpperCase()})</strong></div>
                <div>HW: ${data.hw_type_name || data.hw_type} | FW: ${data.fw_version} | Git: <code>${data.git_hash}</code> | Uptime: ${data.uptime_s}s</div>
                <div>Services: ${data.supported_services ? data.supported_services.join(", ") : "None"}</div>
            `;
        } else if (data.type === "subscribe_response") {
            handleSubscribeResponse(data);
        } else if (data.type === "unsubscribe_response") {
            handleUnsubscribeResponseEvent(data);
            const variant = data.result_code === 0 ? "success" : "warning";
            showToast("UNSUBSCRIBE Response", `Result=${data.result_name || data.result_code}`, variant);
        } else if (data.type === "mode_response") {
            const modeLabel = data.mode_name || data.mode;
            if (typeof data.source === "number") {
                nodeLatestMode[data.source] = modeLabel;
            }
            const modeBadge = document.getElementById("vehicleModeBadge");
            const currentMode = modeBadge ? modeBadge.innerText.trim() : "--";
            if (data.source === 0x03 || currentMode === "--") {
                updateTopHudVehicleMode(modeLabel);
            }
            syncSegmentedControls();
        }
    }

    // 2. TRACTION
    else if (topic === "telemetry/traction") {
        if (data.type === "status") {
            setMetricText("tracSpeedVal", data.speed_mps !== undefined ? data.speed_mps.toFixed(2) : "--");
            setMetricText("tracCurrentVal", data.motor_current_a !== undefined ? data.motor_current_a.toFixed(1) : "--");
            setMetricText("tracInvTempVal", data.inverter_temp_c !== undefined ? data.inverter_temp_c.toFixed(1) : "--");
            setMetricText("tracMotTempVal", data.motor_temp_c !== undefined ? data.motor_temp_c.toFixed(1) : "--");

            if (data.speed_mps !== undefined) {
                latestTracSpeed = data.speed_mps;
                pushSparklineSample(tracHistory.speed, data.speed_mps);
            }
            if (data.motor_current_a !== undefined) {
                pushSparklineSample(tracHistory.current, data.motor_current_a);
            }
            const speedInput = document.getElementById("targetSpeedInput");
            updateTractionCompareBar(latestTracSpeed, speedInput ? parseFloat(speedInput.value) : 0);
            renderSparklineSvg("tracSparklineSvg", [
                { data: tracHistory.speed, color: "var(--deos-accent)", min: 0 },
                { data: tracHistory.current, color: "#ff9f1c", min: 0 },
            ]);
        }
    }

    // 3. STEERING
    else if (topic === "telemetry/steering") {
        if (data.type === "status") {
            setMetricText("strAngleVal", data.angle_deg !== undefined ? data.angle_deg.toFixed(2) : "--");
            setMetricText("strYawVal", data.chassis_yaw_rate_deg_s !== undefined ? data.chassis_yaw_rate_deg_s.toFixed(2) : "--");
            setMetricText("strCurrentVal", data.motor_current_a !== undefined ? data.motor_current_a.toFixed(1) : "--");
            setMetricText("strTempVal", data.motor_temp_c !== undefined ? data.motor_temp_c.toFixed(1) : "--");
            updateSteeringVisual(data.angle_deg, Boolean(data.is_tracking));
        }
    }

    // 4. BRAKE
    else if (topic === "telemetry/brake") {
        if (data.type === "status") {
            setMetricText("brkPosVal", data.position_mm !== undefined ? data.position_mm.toFixed(2) : "--");
            setMetricText("brkForceVal", data.actuator_force_n !== undefined ? data.actuator_force_n.toFixed(0) : "--");
            setMetricText("brkAccelVal", data.chassis_long_accel_mps2 !== undefined ? data.chassis_long_accel_mps2.toFixed(2) : "--");
            setMetricText("brkEpbVal", data.park_brake_state === 1 ? "ENGAGED" : "RELEASED");
            updateEpbButtons(data.park_brake_state);
        }
    }

    // 5. BMS
    else if (topic.startsWith("telemetry/bms")) {
        const isAux = topic.endsWith("aux");
        const prefix = isAux ? "bmsAux" : "bmsMain";

        if (data.type === "status") {
            setMetricText(`${prefix}Volt`, data.pack_voltage_v !== undefined ? data.pack_voltage_v.toFixed(1) : "--");
            setMetricText(`${prefix}Curr`, data.pack_current_a !== undefined ? data.pack_current_a.toFixed(1) : "--");
            setMetricText(`${prefix}Soc`, data.soc_pct !== undefined ? data.soc_pct.toFixed(1) : "--");
            setMetricText(`${prefix}MinCell`, data.min_cell_voltage_v !== undefined ? data.min_cell_voltage_v.toFixed(3) : "--");
            setMetricText(`${prefix}MaxCell`, data.max_cell_voltage_v !== undefined ? data.max_cell_voltage_v.toFixed(3) : "--");
            setMetricText(`${prefix}Temp`, data.bms_temp_c !== undefined ? data.bms_temp_c.toFixed(1) : "--");
            updateBmsDeltaV(prefix, data.min_cell_voltage_v, data.max_cell_voltage_v);
            updateBmsSparkline(prefix, data.pack_voltage_v, data.pack_current_a);
        } else if (data.type === "cell_voltage_item") {
            updateCellVoltageRow(data.cell_index, data.voltage_v);
            document.getElementById("cellStreamStatus").className = "badge bg-warning";
            document.getElementById("cellStreamStatus").innerText = `Streaming Cell #${data.cell_index}...`;
        } else if (data.type === "cell_voltages_complete") {
            if (Array.isArray(data.cells)) {
                data.cells.forEach(c => updateCellVoltageRow(c.index, c.voltage_v));
            }
            document.getElementById("cellStreamStatus").className = "badge bg-success";
            document.getElementById("cellStreamStatus").innerText = `Complete (${data.total_cells} cells streamed)`;
        } else if (data.type === "temperature_item") {
            updateTempRow(data.sensor_index, data.temperature_c);
            document.getElementById("tempStreamStatus").className = "badge bg-warning";
            document.getElementById("tempStreamStatus").innerText = `Streaming Sensor #${data.sensor_index}...`;
        } else if (data.type === "temperatures_complete") {
            document.getElementById("tempStreamStatus").className = "badge bg-success";
            document.getElementById("tempStreamStatus").innerText = `Complete (${data.total_sensors} sensors)`;
        } else if (data.type === "balancing_item") {
            updateBalancingState(data.cell_index, data.balancing);
        } else if (data.type === "balancing_complete") {
            if (Array.isArray(data.cells)) {
                data.cells.forEach(c => updateBalancingState(c.index, Boolean(c.balancing)));
            }
        }
    }

    // 6. DIAGNOSTIC
    else if (topic === "telemetry/diagnostic") {
        const banner = document.getElementById("faultStreamBanner");
        if (data.type === "fault_item") {
            banner.classList.remove("d-none");
            addFaultRow(data.fault);
        } else if (data.type === "faults_complete") {
            banner.className = "alert alert-success py-2 small";
            banner.innerHTML = `<i class="fa-solid fa-circle-check me-2"></i> Stream complete: Received ${data.total_faults} faults (Terminated by <code>0x0000 END_OF_FAULT_LIST</code>).`;
        } else if (data.type === "clear_faults_response") {
            const variant = data.result_code === 0 ? "success" : "warning";
            showToast("CLEAR_FAULTS", `Result=${data.result_name || data.result_code}`, variant);
            document.getElementById("faultsTableBody").innerHTML = '<tr><td colspan="7" class="text-success text-center">Faults cleared successfully.</td></tr>';
        }
    }

    // 7. LIGHTING
    else if (topic === "telemetry/lighting") {
        if (data.type === "status") {
            updateLightingTelemetry(data);
        }
    }

    // 7.5 SENSORS (0x13 IMU)
    else if (topic === "telemetry/sensors") {
        if (data.type === "imu") {
            updateImuTelemetry(data);
        }
    }

    // 8. CONFIG
    else if (topic === "telemetry/config") {
        if (data.type === "parameter_value") {
            if (data.value !== null && data.value !== undefined) {
                document.getElementById("paramValueInput").value = data.value;
                showToast("Parameter Read", `${data.name}: ${data.value} ${data.unit || ""}`.trim(), "info");
            }
        } else if (data.type === "set_parameter_response") {
            const variant = data.result_code === 0 ? "success" : "danger";
            showToast("SET Parameter", `Result: ${data.result_name || data.result_code}`, variant);
        } else if (data.type === "save_parameters_response") {
            const variant = data.result_code === 0 ? "success" : "danger";
            showToast("SAVE Parameters", `Result: ${data.result_name || data.result_code}`, variant);
        } else if (data.type === "restore_defaults_response") {
            const variant = data.result_code === 0 ? "success" : "danger";
            showToast("RESTORE Defaults", `Result: ${data.result_name || data.result_code}`, variant);
        }
    }
}

function showToast(title, message, variant = "info") {
    const container = document.getElementById("toastContainer");
    if (!container) return;

    const borderMap = {
        success: "border-success",
        danger: "border-danger",
        warning: "border-warning",
        info: "border-info",
    };
    const textMap = {
        success: "text-success",
        danger: "text-danger",
        warning: "text-warning",
        info: "text-info",
    };
    const borderClass = borderMap[variant] || "border-info";
    const titleClass = textMap[variant] || "text-info";

    const toastEl = document.createElement("div");
    toastEl.className = `toast align-items-center bg-dark text-light border ${borderClass}`;
    toastEl.setAttribute("role", "status");
    toastEl.setAttribute("aria-live", "polite");
    toastEl.setAttribute("aria-atomic", "true");
    toastEl.innerHTML = `
        <div class="toast-header bg-black text-light border-bottom border-secondary">
            <strong class="me-auto ${titleClass}">${escapeHtml(title)}</strong>
            <button type="button" class="btn-close btn-close-white" data-bs-dismiss="toast" aria-label="Close"></button>
        </div>
        <div class="toast-body small">${escapeHtml(message)}</div>
    `;

    container.appendChild(toastEl);
    if (typeof bootstrap !== "undefined" && bootstrap.Toast) {
        const instance = new bootstrap.Toast(toastEl, { autohide: true, delay: 4000 });
        toastEl.addEventListener("hidden.bs.toast", () => toastEl.remove());
        instance.show();
    } else {
        setTimeout(() => toastEl.remove(), 4000);
    }
}

function escapeHtml(value) {
    return String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function updateHardwareStatusBadge(data) {
    latestHardwareStatus = data;
    const badge = document.getElementById("hwStatusBadge");
    if (badge) {
        const ports = Array.isArray(data.available_ports) ? data.available_ports : [];
        const portCount = ports.length;

        if (data.connected) {
            if (data.mode === "MOCK") {
                badge.className = "badge bg-warning text-dark btn-hw-badge px-3 py-2 me-2";
                badge.innerHTML = `<i class="fa-solid fa-flask me-1"></i> Serial: Mock Mode <i class="fa-solid fa-caret-down ms-1"></i>`;
                badge.title = "Operating in simulated mock mode (click to manage ports)";
            } else {
                const portLabel = escapeHtml(data.port || "Connected");
                badge.className = "badge badge-status-online btn-hw-badge px-3 py-2 me-2";
                badge.innerHTML = `<i class="fa-solid fa-usb me-1"></i> Serial: ${portLabel} <i class="fa-solid fa-caret-down ms-1"></i>`;
                badge.title = `Connected at ${data.port || "unknown port"} @ ${data.baud || 115200} baud (click to switch port)`;
            }
        } else if (data.mode === "SELECT_PORT") {
            badge.className = "badge bg-warning text-dark btn-hw-badge px-3 py-2 me-2";
            badge.innerHTML = `<i class="fa-solid fa-plug-circle-exclamation me-1"></i> Select Port (${portCount}) <i class="fa-solid fa-caret-down ms-1"></i>`;
            badge.title = data.error || "Multiple serial ports detected — click to select";
        } else {
            const countHint = portCount > 0 ? ` (${portCount} found)` : "";
            badge.className = "badge badge-status-offline btn-hw-badge px-3 py-2 me-2";
            badge.innerHTML = `<i class="fa-solid fa-triangle-exclamation me-1"></i> Serial: Disconnected${countHint} <i class="fa-solid fa-caret-down ms-1"></i>`;
            badge.title = data.error || "Click to scan and select serial port";
        }
    }

    renderSerialPortsModal(data);
}

async function openSerialPortModal() {
    const modalEl = document.getElementById("serialPortModal");
    if (!modalEl) return;
    if (!serialPortModalInstance && typeof bootstrap !== "undefined") {
        serialPortModalInstance = new bootstrap.Modal(modalEl);
    }
    if (serialPortModalInstance) {
        serialPortModalInstance.show();
    }
    if (latestHardwareStatus) {
        renderSerialPortsModal(latestHardwareStatus);
    }
    await scanSerialPorts();
}

function renderSerialPortsModal(data) {
    const summaryPort = document.getElementById("serialSummaryPort");
    const summaryMode = document.getElementById("serialSummaryMode");
    const summaryError = document.getElementById("serialSummaryError");
    const baudSelect = document.getElementById("serialBaudSelect");
    const tbody = document.getElementById("serialPortsTableBody");
    if (!tbody || !data) return;

    const ports = Array.isArray(data.available_ports) ? data.available_ports : [];
    const activePort = data.connected ? data.port : null;

    if (summaryPort) {
        summaryPort.innerText = activePort || data.selected_port || "None";
    }
    if (summaryMode) {
        const modeText = `${data.mode || "UNKNOWN"}${data.selection_mode ? ` (${data.selection_mode})` : ""}`;
        summaryMode.innerText = modeText;
        summaryMode.className = data.connected
            ? "badge bg-success ms-2"
            : data.mode === "SELECT_PORT"
                ? "badge bg-warning text-dark ms-2"
                : "badge bg-danger ms-2";
    }
    if (summaryError) {
        summaryError.innerText = data.error || (data.baud ? `Baud: ${data.baud}` : "");
    }
    if (baudSelect && data.baud && Array.from(baudSelect.options).some(o => Number(o.value) === Number(data.baud))) {
        baudSelect.value = String(data.baud);
    }

    if (ports.length === 0) {
        tbody.innerHTML = `<tr><td colspan="5" class="text-center text-secondary py-3">No TTY serial devices detected (/dev/ttyUSB*, /dev/ttyACM*, /dev/ttyAMA*, /dev/rfcomm*).</td></tr>`;
        return;
    }

    tbody.innerHTML = ports.map(p => {
        const isCurrent = Boolean(data.connected && data.port === p.device);
        const isSelected = Boolean(!data.connected && data.selected_port === p.device);
        const descParts = [p.description, p.manufacturer, p.product]
            .filter((v, idx, arr) => v && v !== "n/a" && arr.indexOf(v) === idx);
        const descText = descParts.length > 0 ? descParts.join(" · ") : "Serial Port";
        const vidPid = p.vid && p.pid ? `${p.vid}:${p.pid}` : "--";

        const statusBadge = isCurrent
            ? `<span class="badge bg-success">CONNECTED</span>`
            : isSelected
                ? `<span class="badge bg-warning text-dark">SELECTED</span>`
                : `<span class="badge bg-secondary">AVAILABLE</span>`;

        const actionBtn = isCurrent
            ? `<button type="button" class="btn btn-sm btn-outline-danger" onclick="disconnectSerialPort()">Disconnect</button>`
            : `<button type="button" class="btn btn-sm btn-deos" data-port="${escapeHtml(p.device)}" onclick="connectSerialPort(this.dataset.port)">Connect</button>`;

        return `
            <tr>
                <td><code>${escapeHtml(p.device)}</code></td>
                <td><div class="small text-light">${escapeHtml(descText)}</div>${p.serial_number ? `<div class="small text-secondary">SN: ${escapeHtml(p.serial_number)}</div>` : ""}</td>
                <td><code class="small">${escapeHtml(vidPid)}</code></td>
                <td>${statusBadge}</td>
                <td class="text-end">${actionBtn}</td>
            </tr>
        `;
    }).join("");
}

async function scanSerialPorts() {
    try {
        await fetch("/api/hardware/ports/scan", { method: "POST" });
        const res = await fetch("/api/hardware/ports");
        if (res.ok) {
            const data = await res.json();
            updateHardwareStatusBadge(data);
        }
    } catch (e) {
        console.warn("Failed scanning serial ports:", e);
    }
}

async function sendHardwareSelect(payload) {
    try {
        const res = await fetch("/api/hardware/select", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            alert(`Serial port command failed: ${err.detail || res.statusText}`);
            return;
        }
        setTimeout(fetchHardwareStatus, 400);
    } catch (e) {
        console.error("Failed updating serial port selection:", e);
        alert("Failed communicating with ground station backend.");
    }
}

function getSelectedBaudRate() {
    const el = document.getElementById("serialBaudSelect");
    return el ? parseInt(el.value, 10) : 115200;
}

function connectSerialPort(port) {
    if (!port) return;
    sendHardwareSelect({ action: "select", port, baud: getSelectedBaudRate() });
}

function connectManualSerialPort() {
    const input = document.getElementById("manualSerialPortInput");
    const port = input ? input.value.trim() : "";
    if (!port) return;
    connectSerialPort(port);
}

function selectAutoSerialPort() {
    sendHardwareSelect({ action: "auto", baud: getSelectedBaudRate() });
}

function disconnectSerialPort() {
    sendHardwareSelect({ action: "disconnect" });
}

function getStateBadgeClass(stateName) {
    const upper = String(stateName || "").toUpperCase();
    if (upper === "ACTIVE" || upper === "READY") return "bg-success";
    if (upper === "STANDBY" || upper === "CALIBRATING") return "bg-warning text-dark";
    if (upper === "SAFE") return "bg-info text-dark";
    if (upper === "FAULT") return "bg-danger";
    return "bg-secondary";
}

function markNodeSeen(nodeId, stateName = null, seenTimestampMs = Date.now()) {
    nodeLastSeenMs[nodeId] = seenTimestampMs;
    const isFresh = Date.now() - seenTimestampMs <= NODE_OFFLINE_TIMEOUT_MS;

    const pill = document.getElementById(`pill-node-${nodeId}`);
    const text = document.getElementById(`statustext-node-${nodeId}`);
    const state = document.getElementById(`state-node-${nodeId}`);
    const seen = document.getElementById(`seen-node-${nodeId}`);

    if (pill) pill.className = isFresh ? "status-pill online" : "status-pill offline";
    if (text) text.innerText = isFresh ? "ONLINE" : "OFFLINE";
    if (state && stateName !== null && stateName !== undefined) {
        state.innerHTML = `<span class="badge ${getStateBadgeClass(stateName)}">${stateName}</span>`;
        nodeLatestState[nodeId] = stateName;
        syncSegmentedControls();
    }
    if (nodeId === 0x03 && stateName !== null && stateName !== undefined) {
        updateTopHudVehicleState(stateName);
    }
    if (seen) seen.innerText = new Date(seenTimestampMs).toLocaleTimeString();
}

function updateNodeHeartbeat(nodeId, stateName) {
    markNodeSeen(nodeId, stateName);
}

function applyNodesSnapshot(nodes) {
    const now = Date.now();
    nodes.forEach(n => {
        if (typeof n.node_id === "number") {
            markNodeSeen(n.node_id, n.state_name ?? null, now - (n.age_ms || 0));
        }
    });
}

function checkStaleNodes() {
    const now = Date.now();
    Object.entries(nodeLastSeenMs).forEach(([nodeId, lastMs]) => {
        if (now - lastMs > NODE_OFFLINE_TIMEOUT_MS) {
            const pill = document.getElementById(`pill-node-${nodeId}`);
            const text = document.getElementById(`statustext-node-${nodeId}`);
            if (pill) pill.className = "status-pill offline";
            if (text) text.innerText = "OFFLINE";
        }
    });
}

function updateCellVoltageRow(idx, volt) {
    const existing = bmsCellState[idx] || { index: idx, voltage_v: null, balancing: false };
    existing.voltage_v = Number(volt);
    bmsCellState[idx] = existing;

    const tbody = document.getElementById("cellVoltagesTableBody");
    if (tbody) {
        let row = document.getElementById(`cell-row-${idx}`);
        if (!row) {
            if (tbody.children.length === 1 && tbody.children[0].innerText.includes("No cell data")) {
                tbody.innerHTML = "";
            }
            row = document.createElement("tr");
            row.id = `cell-row-${idx}`;
            tbody.appendChild(row);
        }

        const pct = Math.max(0, Math.min(100, ((existing.voltage_v - 2.8) / (4.2 - 2.8)) * 100));
        const balHtml = existing.balancing
            ? '<span class="badge bg-warning text-dark"><i class="fa-solid fa-bolt me-1"></i>ACTIVE</span>'
            : '<span class="badge bg-secondary">INACTIVE</span>';
        row.innerHTML = `
            <td class="text-white"><strong>#${idx}</strong></td>
            <td><code class="text-info">${existing.voltage_v.toFixed(3)} V</code></td>
            <td style="width: 40%;">
                <div class="progress" style="height: 10px; background-color: #30363d;">
                    <div class="progress-bar bg-info" style="width: ${pct}%;"></div>
                </div>
            </td>
            <td id="cell-bal-${idx}">${balHtml}</td>
        `;
    }

    renderBmsCellGrid();
}

function updateTempRow(idx, temp) {
    const tbody = document.getElementById("tempsTableBody");
    let row = document.getElementById(`temp-row-${idx}`);
    if (!row) {
        if (tbody.children.length === 1 && tbody.children[0].innerText.includes("No temperature")) {
            tbody.innerHTML = "";
        }
        row = document.createElement("tr");
        row.id = `temp-row-${idx}`;
        tbody.appendChild(row);
    }
    const color = temp > 45 ? "danger" : temp > 35 ? "warning" : "success";
    row.innerHTML = `
        <td class="text-white"><strong>Sensor #${idx}</strong></td>
        <td><code class="text-info">${temp.toFixed(1)} °C</code></td>
        <td><span class="badge bg-${color}">${temp > 45 ? "HIGH" : "NORMAL"}</span></td>
    `;
}

function updateBalancingState(idx, isBalancing) {
    const existing = bmsCellState[idx] || { index: idx, voltage_v: null, balancing: false };
    existing.balancing = Boolean(isBalancing);
    bmsCellState[idx] = existing;

    const badge = document.getElementById(`cell-bal-${idx}`);
    if (badge) {
        badge.innerHTML = existing.balancing
            ? '<span class="badge bg-warning text-dark"><i class="fa-solid fa-bolt me-1"></i>ACTIVE</span>'
            : '<span class="badge bg-secondary">INACTIVE</span>';
    }
    renderBmsCellGrid();
}

function addFaultRow(f) {
    const tbody = document.getElementById("faultsTableBody");
    if (tbody.children.length === 1 && tbody.children[0].innerText.includes("No fault records")) {
        tbody.innerHTML = "";
    }
    const sevColor = f.severity === 4 ? "danger" : f.severity === 3 ? "danger" : f.severity === 2 ? "warning" : "info";
    const stateColor = f.state === 1 ? "danger" : f.state === 2 ? "warning" : "secondary";

    const tr = document.createElement("tr");
    tr.innerHTML = `
        <td><code class="text-info fw-bold">${f.fault_code}</code></td>
        <td class="text-white"><strong>${f.name}</strong></td>
        <td class="text-light"><span class="small">${f.description}</span></td>
        <td><span class="badge bg-${sevColor}">${f.severity_name}</span></td>
        <td><span class="badge bg-${stateColor}">${f.state_name}</span></td>
        <td class="text-white font-monospace">${f.occurrence_count}</td>
        <td class="text-white font-monospace">${f.last_occurrence_ms} ms</td>
    `;
    tbody.appendChild(tr);
}

// === Phase 3: Lighting Toggle Switches & 2D Vehicle SVG ===
function onLightToggle(lightId, isOn) {
    sendLightCmd(lightId, Boolean(isOn));
}

function applySvgLightState(ids, stateVal, forceBlink = false, steadyOnly = false) {
    ids.forEach(id => {
        const el = document.getElementById(id);
        if (!el) return;
        el.classList.remove("light-on", "light-blinking");
        if (!steadyOnly && (forceBlink || stateVal === 2)) {
            el.classList.add("light-blinking");
        } else if (stateVal === 1 || (steadyOnly && stateVal === 2)) {
            el.classList.add("light-on");
        }
    });
}

function updateLightingBadge(prefix, stateVal, stateName) {
    const badge = document.getElementById(`badge${prefix}`);
    if (!badge) return;
    badge.innerText = stateName || (stateVal === 1 ? "ON" : stateVal === 2 ? "BLINKING" : stateVal === 3 ? "FAULT" : "OFF");
    if (stateVal === 1) {
        badge.className = "badge bg-success";
    } else if (stateVal === 2) {
        badge.className = "badge bg-warning text-dark";
    } else if (stateVal === 3) {
        badge.className = "badge bg-danger";
    } else {
        badge.className = "badge bg-secondary";
    }
}

function updateLightingTelemetry(data) {
    updateLightingBadge("Headlight", data.headlight, data.headlight_name);
    updateLightingBadge("BrakeLight", data.brake_light, data.brake_light_name);
    updateLightingBadge("TurnLeft", data.turn_left, data.turn_left_name);
    updateLightingBadge("TurnRight", data.turn_right, data.turn_right_name);
    updateLightingBadge("Hazard", data.hazard, data.hazard_name);

    const isLit = (v) => v === 1 || v === 2;
    const toggleMap = [
        ["toggleHeadlight", isLit(data.headlight)],
        ["toggleBrakeLight", isLit(data.brake_light)],
        ["toggleTurnLeft", isLit(data.turn_left)],
        ["toggleTurnRight", isLit(data.turn_right)],
    ];
    toggleMap.forEach(([id, checked]) => {
        const el = document.getElementById(id);
        if (el) el.checked = checked;
    });
    const allToggle = document.getElementById("toggleAllLights");
    if (allToggle) {
        allToggle.checked = toggleMap.every(([, checked]) => checked);
    }

    // 2D Top-Down Vehicle SVG Lamps
    applySvgLightState(["svgHeadlightLeft", "svgHeadlightRight", "svgBeamLeft", "svgBeamRight"], data.headlight, false, true);
    applySvgLightState(["svgBrakeLeft", "svgBrakeRight", "svgBrakeCenter", "svgBrakeGlow"], data.brake_light, false, true);

    const hazardActive = isLit(data.hazard);
    applySvgLightState(["svgTurnFL", "svgTurnRL"], data.turn_left, hazardActive, false);
    applySvgLightState(["svgTurnFR", "svgTurnRR"], data.turn_right, hazardActive, false);

    // Fault flags overlay
    const faultBadge = document.getElementById("lightingFaultBadge");
    if (faultBadge) {
        const rawFlags = String(data.fault_flags ?? "0x00").trim();
        const numericFlags = parseInt(rawFlags, rawFlags.toLowerCase().startsWith("0x") ? 16 : 10);
        if (Number.isFinite(numericFlags) && numericFlags !== 0) {
            faultBadge.innerHTML = `<i class="fa-solid fa-triangle-exclamation me-1"></i>FAULT: ${escapeHtml(rawFlags)}`;
            faultBadge.classList.remove("d-none");
        } else {
            faultBadge.classList.add("d-none");
        }
    }
}

// REST Command API Helper
async function postCommand(payload) {
    try {
        const res = await fetch("/api/command", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const json = await res.json();
        return json;
    } catch (e) {
        console.error("Command post failed:", e);
        alert(`Failed to send command: ${e}`);
    }
}

function quickPing(nodeId) {
    pingStartTime = Date.now();
    postCommand({
        destination: nodeId,
        service: 0x00,
        command: 0x08,
        priority: 0x05,
        ack: false,
        params: { ping_id: (Date.now() & 0xFFFFFFFF) },
    });
}

function sendPing() {
    const nid = parseInt(document.getElementById("pingNodeSelect").value);
    quickPing(nid);
}

function sendGetNodeInfo() {
    const nid = parseInt(document.getElementById("pingNodeSelect").value);
    postCommand({
        destination: nid,
        service: 0x00,
        command: 0x06,
        priority: 0x05,
        ack: true,
        params: {},
    });
}

function sendSetState(targetState) {
    const targetSelect = document.getElementById("stateTargetNodeSelect");
    const dest = targetSelect ? parseInt(targetSelect.value) : 0x03;
    postCommand({
        destination: dest,
        service: 0x00,
        command: 0x02,
        message_class: 0x01,
        priority: 0x01,
        ack: true,
        params: { target_state: targetState },
    });
}

function sendSetMode(targetMode) {
    const targetSelect = document.getElementById("stateTargetNodeSelect");
    const dest = targetSelect ? parseInt(targetSelect.value) : 0x03;
    postCommand({
        destination: dest,
        service: 0x00,
        command: 0x04,
        message_class: 0x01,
        priority: 0x01,
        ack: true,
        params: { target_mode: targetMode },
    });
}

function triggerEStop() {
    if (!estopArmed) {
        estopArmed = true;
        const btn = document.getElementById("estopBtn");
        if (btn) {
            btn.classList.add("armed");
            btn.innerHTML = '<i class="fa-solid fa-triangle-exclamation me-1"></i> CONFIRM E-STOP!';
        }
        showToast("E-Stop Armed", "Click E-STOP again within 4s to confirm", "warning");
        if (estopArmTimer) clearTimeout(estopArmTimer);
        estopArmTimer = setTimeout(disarmEStopButton, 4000);
        return;
    }

    disarmEStopButton();
    setAlarmFrame(true, 8000);
    showToast("EMERGENCY STOP", "EMERGENCY STOP command transmitted", "danger");
    postCommand({
        destination: 0xFF,
        service: 0x00,
        command: 0x05,
        message_class: 0x00, // SAFETY
        priority: 0x00,      // EMERGENCY
        ack: true,
        params: { subcommand: 1 },
    });
}

// Powertrain Actions
function sendSetSpeed() {
    const spd = parseFloat(document.getElementById("targetSpeedInput").value);
    postCommand({
        destination: 0x10,
        service: 0x01,
        command: 0x01,
        ack: false,
        params: { target_speed: spd },
    });
}

function sendSetAngle() {
    const ang = parseFloat(document.getElementById("targetAngleInput").value);
    postCommand({
        destination: 0x11,
        service: 0x02,
        command: 0x01,
        ack: false,
        params: { target_angle: ang },
    });
}

function sendSetBrakeDemand() {
    const dem = parseFloat(document.getElementById("targetDemandInput").value);
    postCommand({
        destination: 0x12,
        service: 0x03,
        command: 0x01,
        ack: false,
        params: { target_brake_demand: dem },
    });
}

function sendSetParkBrake(state) {
    postCommand({
        destination: 0x12,
        service: 0x03,
        command: 0x05,
        ack: true,
        params: { target_park_brake: state },
    });
}

// BMS Actions
function fetchBmsFull(nodeId) {
    // Request basic status + stream cell voltages, temps, and balancing
    postCommand({ destination: nodeId, service: 0x04, command: 0x01, ack: false });
    postCommand({ destination: nodeId, service: 0x04, command: 0x03, ack: false });
    postCommand({ destination: nodeId, service: 0x04, command: 0x05, ack: false });
    postCommand({ destination: nodeId, service: 0x04, command: 0x07, ack: false });
}

// Diagnostic Actions
function sendGetFaults() {
    const nid = parseInt(document.getElementById("diagNodeSelect").value);
    document.getElementById("faultsTableBody").innerHTML = "";
    const banner = document.getElementById("faultStreamBanner");
    banner.classList.remove("d-none");
    banner.className = "alert alert-secondary py-2 small";
    banner.innerHTML = `<i class="fa-solid fa-spinner fa-spin me-2"></i> Requesting faults from Node 0x${nid.toString(16).toUpperCase()}... Waiting for 100 ms stream.`;

    postCommand({
        destination: nid,
        service: 0x06,
        command: 0x02,
        ack: true,
        params: {},
    });
}

function sendClearFaults() {
    const nid = parseInt(document.getElementById("diagNodeSelect").value);
    if (!confirm(`Clear all stored faults on Node 0x${nid.toString(16).toUpperCase()}?`)) return;
    postCommand({
        destination: nid,
        service: 0x06,
        command: 0x03,
        ack: true,
        params: {},
    });
}

// Lighting Actions (Target MUST BE Main STM32 0x03)
function sendLightCmd(lightId, turnOn) {
    postCommand({
        destination: 0x03,
        service: 0x08,
        command: turnOn ? 0x01 : 0x02,
        ack: true,
        params: { light_id: lightId },
    });
}

function sendGetLightingStatus() {
    postCommand({
        destination: 0x03,
        service: 0x08,
        command: 0x03,
        ack: false,
        params: {},
    });
}

// Subscription Engine Actions
function updateSubCommandOptions() {
    if (!registryData) return;
    const srvId = parseInt(document.getElementById("subServiceSelect").value);
    const cmdSelect = document.getElementById("subCommandSelect");
    cmdSelect.innerHTML = "";

    const srvNames = { 0: "SYSTEM", 1: "TRACTION", 2: "STEERING", 3: "BRAKE", 4: "BMS", 7: "SENSORS", 8: "LIGHTING" };
    const srvName = srvNames[srvId] || "SYSTEM";
    const cmds = registryData.commands[srvName] || [];

    cmds.forEach(c => {
        const opt = document.createElement("option");
        opt.value = c.id;
        opt.innerText = `0x${c.id.toString(16).padStart(2, "0").toUpperCase()} - ${c.name}`;
        cmdSelect.appendChild(opt);
    });
}

function setSubInterval(ms) {
    document.getElementById("subIntervalInput").value = ms;
}

function sendSubscribeRequest() {
    const dest = parseInt(document.getElementById("subTargetNode").value);
    const srv = parseInt(document.getElementById("subServiceSelect").value);
    const cmd = parseInt(document.getElementById("subCommandSelect").value);
    const interval = parseInt(document.getElementById("subIntervalInput").value);
    const ttl = parseInt(document.getElementById("subTtlInput").value);

    postCommand({
        destination: dest,
        service: 0x00,
        command: 0x0A,
        ack: true,
        params: {
            target_service: srv,
            target_command: cmd,
            interval_ms: interval,
            lease_ttl_s: ttl,
        },
    });
}

function handleSubscribeResponse(data) {
    const variant = data.result_code === 0 ? "success" : "danger";
    showToast(
        "SUBSCRIBE Response",
        `Result=${data.result_name || data.result_code} | Assigned Interval=${data.actual_interval_ms} ms`,
        variant
    );
    upsertSubscriptionFromResponse(data);
}

function renderSubscriptions() {
    const tbody = document.getElementById("subscriptionsTableBody");
    const countBadge = document.getElementById("subscriptionsCountBadge");
    if (!tbody) return;

    const subs = Array.from(trackedSubscriptions.values()).sort((a, b) => {
        if (a.isLocalGcs !== b.isLocalGcs) return a.isLocalGcs ? -1 : 1;
        if (a.owner !== b.owner) return a.owner - b.owner;
        if (a.producer !== b.producer) return a.producer - b.producer;
        if (a.service !== b.service) return a.service - b.service;
        return a.command - b.command;
    });

    if (countBadge) {
        if (subs.length === 0) {
            countBadge.className = "badge bg-secondary tabular-nums";
            countBadge.innerText = "0 Active";
        } else {
            const gcsCount = subs.filter(s => s.isLocalGcs).length;
            const obsCount = subs.length - gcsCount;
            countBadge.className = "badge bg-success tabular-nums";
            countBadge.innerText = `${subs.length} Active (${gcsCount} GCS · ${obsCount} Observed)`;
        }
    }

    if (subs.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="text-secondary text-center py-3">No active or observed subscriptions yet.</td></tr>';
        return;
    }

    tbody.innerHTML = subs.map(sub => {
        const ownerHex = formatHexByte(sub.owner);
        const ownerBadge = sub.isLocalGcs
            ? `<span class="badge bg-success">${escapeHtml(ownerHex)} GCS</span>`
            : `<span class="badge bg-info text-dark">${escapeHtml(ownerHex)} ${escapeHtml(sub.ownerName)} · Observed</span>`;
        const prodHex = formatHexByte(sub.producer);
        const srvName = resolveServiceName(sub.service);
        const cmdName = resolveCommandName(sub.service, sub.command);
        const intervalHtml = sub.interval === 65535
            ? '<span class="badge bg-warning text-dark">On-Change (0xFFFF)</span>'
            : `<span class="tabular-nums">${escapeHtml(sub.interval)} ms</span>`;
        const lastRenewed = new Date(sub.lastRenewedMs).toLocaleTimeString();
        const actionHtml = sub.isLocalGcs
            ? `<button type="button" class="btn btn-sm btn-outline-danger" onclick="sendUnsubscribe(${sub.producer}, ${sub.service}, ${sub.command})">UNSUBSCRIBE</button>`
            : '<span class="badge bg-dark border border-secondary text-secondary">Observed</span>';

        return `
            <tr>
                <td>${ownerBadge}</td>
                <td><code>${escapeHtml(prodHex)}</code> <span class="small text-light">${escapeHtml(sub.producerName)}</span></td>
                <td><span class="small">${escapeHtml(formatHexByte(sub.service))} ${escapeHtml(srvName)}</span></td>
                <td><span class="small">${escapeHtml(formatHexByte(sub.command))} ${escapeHtml(cmdName)}</span></td>
                <td>${intervalHtml}</td>
                <td class="small text-secondary tabular-nums">${escapeHtml(lastRenewed)}</td>
                <td class="text-end">${actionHtml}</td>
            </tr>
        `;
    }).join("");
}

function sendUnsubscribe(nodeId, serviceId, commandId) {
    recordPendingUnsubscribe(0x02, nodeId, serviceId, commandId);
    postCommand({
        destination: nodeId,
        service: 0x00,
        command: 0x0B,
        ack: true,
        params: {
            target_service: serviceId,
            target_command: commandId,
        },
    });
    trackedSubscriptions.delete(`2:${nodeId}:${serviceId}:${commandId}`);
    renderSubscriptions();
}

// Parameter Configuration Actions
function updateParameterList() {
    if (!registryData) return;
    const srv = parseInt(document.getElementById("paramServiceSelect").value);
    const pSelect = document.getElementById("paramSelect");
    pSelect.innerHTML = "";

    const params = registryData.parameters.filter(p => p.service_id === srv);
    params.forEach(p => {
        const opt = document.createElement("option");
        opt.value = p.param_id;
        opt.innerText = `${p.param_id_hex} - ${p.name}`;
        pSelect.appendChild(opt);
    });
    onParameterSelected();
}

function onParameterSelected() {
    if (!registryData) return;
    const srv = parseInt(document.getElementById("paramServiceSelect").value);
    const pid = parseInt(document.getElementById("paramSelect").value);
    const param = registryData.parameters.find(p => p.service_id === srv && p.param_id === pid);

    if (param) {
        document.getElementById("paramDetailName").innerText = `${param.param_id_hex}: ${param.name} (${param.data_type})`;
        document.getElementById("paramDetailDesc").innerText = `${param.description} | Scale: ${param.scale} | Unit: [${param.unit || "-"}] | Bounds: [${param.min_val} to ${param.max_val}]`;
        document.getElementById("paramUnitLabel").innerText = param.unit ? `(${param.unit})` : "";
        document.getElementById("paramValueInput").value = param.default_val || 0;
    }
}

function sendGetParameter() {
    const srv = parseInt(document.getElementById("paramServiceSelect").value);
    const pid = parseInt(document.getElementById("paramSelect").value);
    const dest = srv === 1 ? 0x10 : srv === 2 ? 0x11 : 0x12;

    postCommand({
        destination: dest,
        service: srv,
        command: 0xE0,
        message_class: 0x04, // REQUEST
        ack: true,
        params: { param_id: pid },
    });
}

function sendSetParameter() {
    const srv = parseInt(document.getElementById("paramServiceSelect").value);
    const pid = parseInt(document.getElementById("paramSelect").value);
    const val = parseFloat(document.getElementById("paramValueInput").value);
    const dest = srv === 1 ? 0x10 : srv === 2 ? 0x11 : 0x12;

    postCommand({
        destination: dest,
        service: srv,
        command: 0xE1,
        message_class: 0x06, // CONFIG
        ack: true,
        params: { param_id: pid, value: val },
    });
}

function sendSaveParameters() {
    const srv = parseInt(document.getElementById("paramServiceSelect").value);
    const dest = srv === 1 ? 0x10 : srv === 2 ? 0x11 : 0x12;

    postCommand({
        destination: dest,
        service: srv,
        command: 0xE2,
        message_class: 0x06, // CONFIG
        ack: true,
        params: {},
    });
}

// === Phase 8: Packet Trace 2.0 (Bus Sniffer Toolbar & Ring Buffer) ===
let traceMaxEntries = 500;
const traceBuffer = [];
const tracePausedQueue = [];
let tracePaused = false;
let traceViewMode = "json";

function parseHexOrInt(val) {
    if (typeof val === "number" && Number.isFinite(val)) return val;
    if (typeof val === "string" && val.trim() !== "") {
        const parsed = parseInt(val.trim(), val.trim().toLowerCase().startsWith("0x") ? 16 : 10);
        return Number.isFinite(parsed) ? parsed : null;
    }
    return null;
}

function buildTraceEntry(topic, data) {
    const now = new Date();
    const time = now.toLocaleTimeString();
    const tsIso = now.toISOString();
    const jsonText = JSON.stringify(data);
    const fi = data && typeof data === "object" ? data.frame_info : null;

    const srcId = parseHexOrInt(data?.source ?? fi?.src);
    const dstId = parseHexOrInt(data?.destination ?? fi?.dest);
    const srcName = data?.source_name || fi?.src_name || (srcId !== null ? formatHexByte(srcId) : "");
    const dstName = data?.destination_name || fi?.dest_name || (dstId !== null ? formatHexByte(dstId) : "");
    const className = String(data?.class_name || fi?.class_name || "").toUpperCase();
    const svcName = data?.service_name || fi?.service_name || "";
    const cmdName = data?.command_name || fi?.command_name || "";
    const svcCmd = [svcName, cmdName].filter(Boolean).join(" / ") || (data?.status ? String(data.status) : "--");

    let summary = "";
    if (data && typeof data === "object") {
        if (data.type === "state_response" && data.state_name) summary = `state=${data.state_name}`;
        else if (data.type === "heartbeat" && data.state_name) summary = `hb=${data.state_name}`;
        else if (data.type === "subscribe_request") summary = `svc=${data.target_service} cmd=${data.target_command} ${data.interval_ms}ms`;
        else if (data.type === "subscribe_response") summary = `${data.result_name || data.result_code} ${data.actual_interval_ms ?? ""}ms`;
        else if (data.type === "imu" && data.accel_mps2) summary = `a=[${data.accel_mps2.x},${data.accel_mps2.y},${data.accel_mps2.z}]`;
        else if (data.status) summary = `${data.status}${data.crc ? ` ${data.crc}` : ""}`;
        else if (data.type) summary = data.type;
        else summary = jsonText;
    } else {
        summary = jsonText;
    }

    const srcLabel = srcId !== null ? `${formatHexByte(srcId)} ${srcName}`.trim() : "--";
    const dstLabel = dstId !== null ? `${formatHexByte(dstId)} ${dstName}`.trim() : "--";
    const searchText = `${topic} ${srcLabel} ${dstLabel} ${className} ${svcCmd} ${summary} ${jsonText}`.toLowerCase();

    return {
        time,
        tsIso,
        topic,
        data,
        jsonText,
        srcId,
        srcLabel,
        dstId,
        dstLabel,
        className,
        svcCmd,
        summary,
        searchText,
    };
}

function getActiveTraceFilters() {
    const topic = document.getElementById("traceFilterTopic")?.value || "";
    const srcRaw = document.getElementById("traceFilterSource")?.value || "";
    const dstRaw = document.getElementById("traceFilterDest")?.value || "";
    const cls = document.getElementById("traceFilterClass")?.value || "";
    const search = (document.getElementById("traceFilterSearch")?.value || "").trim().toLowerCase();
    return {
        topic,
        srcId: srcRaw !== "" ? parseInt(srcRaw, 10) : null,
        dstId: dstRaw !== "" ? parseInt(dstRaw, 10) : null,
        cls,
        search,
    };
}

function matchesTraceFilter(entry, filters) {
    if (filters.topic && entry.topic !== filters.topic) return false;
    if (filters.srcId !== null && entry.srcId !== filters.srcId) return false;
    if (filters.dstId !== null && entry.dstId !== filters.dstId) return false;
    if (filters.cls && entry.className !== filters.cls) return false;
    if (filters.search && !entry.searchText.includes(filters.search)) return false;
    return true;
}

function getFilteredTraceEntries() {
    const filters = getActiveTraceFilters();
    return traceBuffer.filter(e => matchesTraceFilter(e, filters));
}

function createJsonLogElement(entry) {
    const div = document.createElement("div");
    div.className = "log-entry";
    div.innerHTML = `<span class="log-time">[${escapeHtml(entry.time)}]</span> <span class="log-topic">${escapeHtml(entry.topic)}</span>: <span class="log-data">${escapeHtml(entry.jsonText)}</span>`;
    return div;
}

function createTableLogRow(entry) {
    const tr = document.createElement("tr");
    const classBadge = entry.className
        ? `<span class="trace-class-badge trace-class-${escapeHtml(entry.className)}">${escapeHtml(entry.className)}</span>`
        : '<span class="text-secondary">--</span>';
    tr.innerHTML = `
        <td class="text-secondary tabular-nums">${escapeHtml(entry.time)}</td>
        <td><span class="log-topic">${escapeHtml(entry.topic)}</span></td>
        <td class="tabular-nums">${escapeHtml(entry.srcLabel)} → ${escapeHtml(entry.dstLabel)}</td>
        <td>${classBadge}</td>
        <td class="text-light">${escapeHtml(entry.svcCmd)}</td>
        <td class="trace-summary-cell" title="${escapeHtml(entry.jsonText)}">${escapeHtml(entry.summary)}</td>
    `;
    return tr;
}

function updateTraceMeta() {
    const countBadge = document.getElementById("traceCountBadge");
    if (countBadge) {
        const filteredLen = getFilteredTraceEntries().length;
        countBadge.innerText = filteredLen !== traceBuffer.length
            ? `${filteredLen} shown / ${traceBuffer.length} (max ${traceMaxEntries})`
            : `${traceBuffer.length} / ${traceMaxEntries}`;
    }

    const pauseBtn = document.getElementById("tracePauseBtn");
    if (pauseBtn) {
        pauseBtn.classList.toggle("paused", tracePaused);
        if (tracePaused) {
            pauseBtn.innerHTML = `<i class="fa-solid fa-play me-1"></i>Paused (+${tracePausedQueue.length})`;
        } else {
            pauseBtn.innerHTML = '<i class="fa-solid fa-pause me-1"></i>Pause';
        }
    }
}

function renderTraceViews() {
    const entries = getFilteredTraceEntries();
    if (traceViewMode === "json") {
        const box = document.getElementById("logBox");
        if (!box) return;
        const frag = document.createDocumentFragment();
        entries.forEach(entry => frag.appendChild(createJsonLogElement(entry)));
        box.innerHTML = "";
        box.appendChild(frag);
        box.scrollTop = box.scrollHeight;
    } else {
        const tbody = document.getElementById("traceTableBody");
        const wrap = document.getElementById("traceTableWrap");
        if (!tbody) return;
        const frag = document.createDocumentFragment();
        entries.forEach(entry => frag.appendChild(createTableLogRow(entry)));
        tbody.innerHTML = "";
        tbody.appendChild(frag);
        if (wrap) wrap.scrollTop = wrap.scrollHeight;
    }
    updateTraceMeta();
}

function logPacket(topic, data) {
    const entry = buildTraceEntry(topic, data);

    if (tracePaused) {
        tracePausedQueue.push(entry);
        const maxQueue = traceMaxEntries * 2;
        if (tracePausedQueue.length > maxQueue) {
            tracePausedQueue.splice(0, tracePausedQueue.length - maxQueue);
        }
        updateTraceMeta();
        return;
    }

    traceBuffer.push(entry);
    while (traceBuffer.length > traceMaxEntries) {
        traceBuffer.shift();
    }

    if (matchesTraceFilter(entry, getActiveTraceFilters())) {
        if (traceViewMode === "json") {
            const box = document.getElementById("logBox");
            if (box) {
                box.appendChild(createJsonLogElement(entry));
                while (box.children.length > traceMaxEntries) {
                    box.removeChild(box.firstChild);
                }
                box.scrollTop = box.scrollHeight;
            }
        } else {
            const tbody = document.getElementById("traceTableBody");
            const wrap = document.getElementById("traceTableWrap");
            if (tbody) {
                tbody.appendChild(createTableLogRow(entry));
                while (tbody.children.length > traceMaxEntries) {
                    tbody.removeChild(tbody.firstChild);
                }
                if (wrap) wrap.scrollTop = wrap.scrollHeight;
            }
        }
    }
    updateTraceMeta();
}

function toggleTracePause() {
    tracePaused = !tracePaused;
    if (!tracePaused && tracePausedQueue.length > 0) {
        tracePausedQueue.forEach(entry => traceBuffer.push(entry));
        tracePausedQueue.length = 0;
        while (traceBuffer.length > traceMaxEntries) {
            traceBuffer.shift();
        }
        renderTraceViews();
        return;
    }
    updateTraceMeta();
}

function setTraceViewMode(mode) {
    traceViewMode = mode === "table" ? "table" : "json";
    const jsonBox = document.getElementById("logBox");
    const tableWrap = document.getElementById("traceTableWrap");
    const btnJson = document.getElementById("btnTraceViewJson");
    const btnTable = document.getElementById("btnTraceViewTable");
    if (jsonBox) jsonBox.classList.toggle("d-none", traceViewMode !== "json");
    if (tableWrap) tableWrap.classList.toggle("d-none", traceViewMode !== "table");
    if (btnJson) btnJson.classList.toggle("active", traceViewMode === "json");
    if (btnTable) btnTable.classList.toggle("active", traceViewMode === "table");
    renderTraceViews();
}

function onTraceFilterChanged() {
    renderTraceViews();
}

function resetTraceFilters() {
    ["traceFilterTopic", "traceFilterSource", "traceFilterDest", "traceFilterClass", "traceFilterSearch"].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = "";
    });
    renderTraceViews();
}

function setTraceLimit(val) {
    const num = parseInt(val, 10);
    if (!Number.isFinite(num) || num < 50) return;
    traceMaxEntries = num;
    while (traceBuffer.length > traceMaxEntries) {
        traceBuffer.shift();
    }
    renderTraceViews();
}

function exportTraceLogs() {
    const entries = getFilteredTraceEntries();
    if (entries.length === 0) {
        showToast("Export Trace", "No matching log entries to export.", "warning");
        return;
    }
    const payload = entries.map(e => ({ timestamp: e.tsIso, topic: e.topic, data: e.data }));
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    a.href = url;
    a.download = `deos-trace-${stamp}.json`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast("Export Trace", `Downloaded ${entries.length} log entries.`, "success");
}

async function copyTraceLogs() {
    const entries = getFilteredTraceEntries();
    if (entries.length === 0) {
        showToast("Copy Trace", "No matching log entries to copy.", "warning");
        return;
    }
    const text = traceViewMode === "json"
        ? entries.map(e => `[${e.time}] ${e.topic}: ${e.jsonText}`).join("\n")
        : JSON.stringify(entries.map(e => ({ timestamp: e.tsIso, topic: e.topic, data: e.data })), null, 2);

    try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
        } else {
            const ta = document.createElement("textarea");
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            ta.remove();
        }
        showToast("Copy Trace", `Copied ${entries.length} entries to clipboard.`, "success");
    } catch (e) {
        showToast("Copy Trace", `Clipboard copy failed: ${e}`, "danger");
    }
}

function clearLogs() {
    traceBuffer.length = 0;
    tracePausedQueue.length = 0;
    const box = document.getElementById("logBox");
    const tbody = document.getElementById("traceTableBody");
    if (box) box.innerHTML = "";
    if (tbody) tbody.innerHTML = "";
    updateTraceMeta();
}

