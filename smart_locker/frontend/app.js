/**
 * @fileoverview Client-side state machine for the kiosk touch UI. Manages screen
 *               transitions, API communication, SSE event handling, and user
 *               interaction flow across idle, auth, menu, locker availability,
 *               return, detail, registration, admin, Register Device (PM + slot
 *               + NFC), return-slot, software-update, and appliance shutdown overlays.
 * @project smart_locker/frontend
 * @description Demo mode (?demo), circle-reveal transitions, split text,
 *              inactivity countdown, and self-registration.
 */

/* ============================================================
   STATE — single source of truth for the UI
============================================================ */
/** Whether to use demo mode with mock data. Enabled by adding ?demo to the URL. */
const USE_DEMO = new URLSearchParams(window.location.search).has('demo');

/* ============================================================
   PERFORMANCE MODE
   window.__LITE__ is set by the detection script in index.html
   (low-power host / prefers-reduced-motion / ?lite). PERF.lite is
   the LIVE flag every effect consults, so a runtime FPS downgrade
   (see enableLite) instantly stops the heavy work. Pointer-driven
   effects (custom cursor, magnetic hover, mouse parallax) are also
   gated on canHover, so they never run on the touch panel.
============================================================ */
const PERF = { lite: !!window.__LITE__ };
const canHover = window.matchMedia('(hover: hover) and (pointer: fine)').matches;

/** Site noun for the locker join key. API field stays pm_number. */
let ASSET_LABEL = 'PM number';

/**
 * Apply the site join-key label to kiosk copy (Register Device, detail pane).
 * @param {string} label - Display noun from GET /api/config.
 */
function applyAssetLabels(label) {
  const text = (label || '').trim() || 'PM number';
  ASSET_LABEL = text;
  const detail = document.getElementById('detail-pm-label');
  if (detail) detail.textContent = text;
  const adminDesc = document.getElementById('admin-register-device-desc');
  if (adminDesc) adminDesc.textContent = `${text}, slot, then tap NFC`;
  const listHint = document.getElementById('bind-list-hint');
  if (listHint) {
    listHint.textContent =
      `Add a unit from the Excel list (${text} + slot), then tap its sticker. Existing rows can bind, unbind, change slot, or change owner.`;
  }
  const addHint = document.getElementById('bind-add-hint');
  if (addHint) {
    addHint.textContent =
      'Pick a unit waiting for the locker, choose a slot, then tap the sticker.';
  }
  const search = document.getElementById('bind-search');
  if (search) search.placeholder = `Search name or ${text}…`;
  const addSearch = document.getElementById('bind-add-search');
  if (addSearch) addSearch.placeholder = `Search name or ${text}…`;
}

/**
 * Load SMART_LOCKER_ASSET_LABEL, session timeout, pending bind TTL, slot bounds, and max_borrows from the backend.
 * Demo mode keeps the defaults.
 * @returns {Promise<void>}
 */
async function loadSiteConfig() {
  if (USE_DEMO) return;
  try {
    const res = await fetch('/api/config');
    if (!res.ok) return;
    const cfg = await res.json();
    if (cfg && typeof cfg.asset_label === 'string') applyAssetLabels(cfg.asset_label);
    if (cfg && typeof cfg.calibration_warn_days === 'number' && cfg.calibration_warn_days >= 0) {
      window.SMART_LOCKER_CAL_WARN_DAYS = Math.floor(cfg.calibration_warn_days);
    }
    if (cfg && typeof cfg.max_borrows === 'number' && cfg.max_borrows >= 1) {
      S.maxBorrows = Math.floor(cfg.max_borrows);
      setMenuBorrowCount(S.devices);
    }
    if (cfg && typeof cfg.session_timeout_seconds === 'number' && cfg.session_timeout_seconds >= 1) {
      S.cdSeconds = Math.floor(cfg.session_timeout_seconds);
      S.cdWarnAt = Math.min(10, S.cdSeconds - 1);
    }
    if (cfg && typeof cfg.pending_bind_ttl_seconds === 'number' && cfg.pending_bind_ttl_seconds >= 1) {
      S.pendingBindTtlSeconds = cfg.pending_bind_ttl_seconds;
    }
    if (cfg && typeof cfg.default_visible_slots === 'number' && cfg.default_visible_slots >= 1) {
      S.defaultVisibleSlots = cfg.default_visible_slots;
    }
    if (cfg && typeof cfg.max_locker_slot === 'number' && cfg.max_locker_slot >= 1) {
      S.maxLockerSlot = cfg.max_locker_slot;
      // Widen the slot-jump maxlength so ceilings >= 10000 stay typeable
      // (index.html ships maxlength="4" for the default 3-digit ceiling).
      const jumpMax = String(Math.max(4, String(S.maxLockerSlot).length));
      const addJump = document.getElementById('bind-add-slot-jump');
      const changeJump = document.getElementById('bind-change-slot-jump');
      if (addJump) addJump.setAttribute('maxlength', jumpMax);
      if (changeJump) changeJump.setAttribute('maxlength', jumpMax);
    }
  } catch (_) { /* keep built-in label */ }
  // Preload active admin names so "Contact an admin" hints on auth-failed and
  // self-registration screens always list who to contact.
  apiGetRegistrants();
}

/**
 * Switch to lite mode at runtime (called by the FPS probe on a janky host).
 * Adds the html.lite class so the CSS strips the heavy effects, flips the
 * live PERF.lite flag (the cursor loop and parallax/magnetic handlers all
 * bail on it), and persists the choice for this machine.
 */
function enableLite() {
  if (PERF.lite) return;
  PERF.lite = true;
  document.documentElement.classList.add('lite');
  try { localStorage.setItem('sl_lite', '1'); } catch (_) { /* storage unavailable */ }
}

const S = {
  screen:     'idle',   // current screen id
  user:       null,     // { id, name, role }
  devices:    [],
  selected:   null,     // device object open in detail overlay
  mode:       null,     // 'borrow' | 'return'
  prevScreen: null,     // screen that was active before an overlay opened
  idleTimer:  null,
  cdTimer:    null,
  cdSeconds:  120,      // matches SESSION_TIMEOUT_SECONDS in settings.py
  cdWarnAt:   10,       // show warning when N seconds remain
  pendingBindTtlSeconds: 60, // matches PENDING_BIND_TTL_SECONDS in settings.py
  defaultVisibleSlots: 12, // matches DEFAULT_VISIBLE_SLOTS in settings.py
  maxLockerSlot: 500,   // matches MAX_LOCKER_SLOT in settings.py
  maxBorrows: 15,       // matches MAX_BORROWS in settings.py
  borrowedCount: 0,     // current user's active borrow count
  customSlotCount: 0,   // session-expandable slot count for the admin slot grid
  lastClickX: null,     // track click origin for circle reveal
  lastClickY: null,
  adminRegistration: false, // true when admin-initiated manual registration is in progress
  adminNames: [],       // active admin display names from GET /api/registrants
  updating:   false,    // software-update overlay is up; SSE must not navigate
};

/** @type {string|null} Currently selected registrant name from the name list */
let selectedRegistrantName = null;

/* ============================================================
   DEMO DATA — remove when real API is connected
============================================================ */
const DEMO_USERS = [
  { id: 1, name: 'Alex Johnson', role: 'admin' },
  { id: 2, name: 'Jamie Lee',    role: 'user'  },
  { id: 3, name: 'Morgan Chen',  role: 'user'  },
];
/** @type {number} Index into DEMO_USERS, cycles on each simulated card tap */
let demoUserIdx = 0;

const DEMO_DEVICES = [
  { id:1, pm_number:'PM-001', name:'Keysight DSOX3054T',  device_type:'Oscilloscope',   serial_number:'MY12345678',  manufacturer:'Keysight',       model:'DSOX3054T',   barcode:'490001', locker_slot:1,  description:null, image_path:null, calibration_due:'2026-09-15', status:'available',   borrower_name:null, has_tag:false },
  { id:2, pm_number:'PM-002', name:'Rohde & Schwarz HMC8043', device_type:'Power Supply', serial_number:'RS-HMC-042', manufacturer:'Rohde & Schwarz', model:'HMC8043',    barcode:'490002', locker_slot:2,  description:null, image_path:null, calibration_due:'2026-11-01', status:'borrowed',    borrower_name:'Sarah K.' },
  { id:3, pm_number:'PM-003', name:'Fluke 87V',           device_type:'Multimeter',     serial_number:'FL-87V-007',  manufacturer:'Fluke',          model:'87V',         barcode:'490003', locker_slot:3,  description:null, image_path:null, calibration_due:'2026-06-30', status:'available',   borrower_name:null       },
  { id:4, pm_number:'PM-004', name:'Keysight 34465A',     device_type:'Multimeter',     serial_number:'MY98765432',  manufacturer:'Keysight',       model:'34465A',      barcode:'490004', locker_slot:4,  description:null, image_path:null, calibration_due:null,         status:'available',   borrower_name:null       },
  { id:5, pm_number:'PM-005', name:'Fluke i400s',         device_type:'Current Probe',  serial_number:null,          manufacturer:'Fluke',          model:'i400s',       barcode:'490005', locker_slot:5,  description:null, image_path:null, calibration_due:'2027-01-15', status:'borrowed',    borrower_name:'You'      },
  { id:6, pm_number:'PM-006', name:'Tektronix TBS2104X',  device_type:'Oscilloscope',   serial_number:'TEK-TBS-099', manufacturer:'Tektronix',      model:'TBS2104X',    barcode:'490006', locker_slot:6,  description:null, image_path:null, calibration_due:'2026-08-20', status:'available',   borrower_name:null       },
  { id:7, pm_number:'PM-007', name:'Hioki DT4282',        device_type:'Multimeter',     serial_number:null,          manufacturer:'Hioki',          model:'DT4282',      barcode:'490007', locker_slot:7,  description:null, image_path:null, calibration_due:null,         status:'available',   borrower_name:null       },
  { id:8, pm_number:'PM-008', name:'Megger MIT485/2',     device_type:'Insulation Tester', serial_number:'MEG-485-002', manufacturer:'Megger',      model:'MIT485/2',    barcode:'490008', locker_slot:8,  description:null, image_path:null, calibration_due:'2026-12-01', status:'maintenance', borrower_name:null       },
];

/** @type {string[]} Demo registrant names for testing the name list without backend */
const DEMO_REGISTRANTS = [
  'Alice Bauer', 'Bob Fischer', 'Clara Hoffmann', 'David Klein',
  'Eva Meier', 'Felix Schneider', 'Greta Weber', 'Hans Richter',
  'Irene Schwarz', 'Jan Lehmann', 'Katrin Braun', 'Lars Werner',
];

/* ============================================================
   API — real fetch() calls with demo fallback
============================================================ */
/**
 * Authenticate a user by NFC card tap. In demo mode, cycles through demo users.
 * In live mode, auth is handled via SSE, so this only applies to demo.
 * @param {string} uid_hmac - The HMAC hash of the card UID.
 * @returns {Promise<Object>} Result with success boolean and optional user object.
 */
async function apiAuthTap(uid_hmac) {
  if (USE_DEMO) {
    await sleep(380); // simulate network latency
    const user = DEMO_USERS[demoUserIdx++ % DEMO_USERS.length];
    return { success: true, user };
  }
  // In live mode, auth comes via SSE — this is only called in demo mode
  return { success: false };
}

/**
 * Fetch all devices from the API. Returns demo data when in demo mode.
 * @returns {Promise<Array<Object>>} Array of device objects, or empty array on error.
 */
async function apiGetDevices() {
  if (USE_DEMO) { await sleep(280); return DEMO_DEVICES.filter(d => d.has_tag); } // simulate fetch latency
  const res = await fetch('/api/devices');
  if (!res.ok) return [];
  return await res.json();
}

/**
 * Fetch every locker unit for the admin manage list — untagged rows
 * included, since binding a sticker is what the list is for.
 * @returns {Promise<Array<Object>>} Array of device objects, or empty array on error.
 */
async function apiGetAdminDevices() {
  if (USE_DEMO) { await sleep(280); return DEMO_DEVICES; }
  const res = await fetch('/api/admin/devices');
  if (!res.ok) throw new Error('admin devices fetch failed: ' + res.status);
  return await res.json();
}

/**
 * Borrow a device by ID. In demo mode, updates the local device status directly.
 * @param {number} device_id - The database ID of the device to borrow.
 * @returns {Promise<Object>} Result with success boolean and message string.
 */
async function apiBorrow(device_id) {
  if (USE_DEMO) {
    await sleep(480); // simulate borrow API round-trip
    const d = S.devices.find(x => x.id === device_id);
    const held = S.devices.filter(x => x.borrower_name === 'You').length;
    if (held >= S.maxBorrows) {
      return {
        success: false,
        message: `Could not borrow ${d?.name ?? 'Device'}: borrow limit reached (${held}/${S.maxBorrows}).`,
      };
    }
    const calS = d ? calState(d) : null;
    const calW = d ? calWarningText(d) : null;
    if (d) { d.status = 'borrowed'; d.borrower_name = 'You'; }
    return {
      success: true,
      message: `${d?.name ?? 'Device'} borrowed.`,
      device_id: d?.id ?? device_id,
      device_name: d?.name ?? 'Device',
      pm_number: d?.pm_number ?? null,
      locker_slot: d?.locker_slot ?? null,
      calibration_state: calS,
      calibration_warning: calW,
    };
  }
  const res = await fetch(`/api/devices/${device_id}/borrow`, { method: 'POST' });
  return await res.json();
}

/**
 * Return a borrowed device by ID. In demo mode, resets the local device status.
 * @param {number} device_id - The database ID of the device to return.
 * @returns {Promise<Object>} Result with success boolean and message string.
 */
async function apiReturn(device_id) {
  if (USE_DEMO) {
    await sleep(480); // simulate return API round-trip
    const d = S.devices.find(x => x.id === device_id);
    if (d) { d.status = 'available'; d.borrower_name = null; }
    return {
      success: true,
      message: `${d?.name ?? 'Device'} returned.`,
      device_id: d?.id ?? device_id,
      device_name: d?.name ?? 'Device',
      pm_number: d?.pm_number ?? null,
      locker_slot: d?.locker_slot ?? null,
    };
  }
  const res = await fetch(`/api/devices/${device_id}/return`, { method: 'POST' });
  return await res.json();
}

/**
 * End the current user session. Calls the backend session-end endpoint in live mode.
 * @returns {Promise<void>}
 */
async function apiEndSession() {
  if (USE_DEMO) { await sleep(200); return; } // simulate session end
  await fetch('/api/session/end', { method: 'POST' }).catch(() => {});
}

/**
 * Start the user self-registration flow by sending the user's name to the backend.
 * The backend then waits for the next NFC tap to associate a card with that name.
 * @param {string} name - The display name the new user entered.
 * @returns {Promise<Object>} Result with success boolean and optional error detail.
 */
async function apiStartRegistration(name) {
  if (USE_DEMO) {
    await sleep(400); // simulate registration API round-trip
    return { success: true };
  }
  const res = await fetch('/api/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
  return await res.json();
}

/**
 * Cancel an in-progress registration request on the backend.
 * @returns {Promise<void>}
 */
async function apiCancelRegistration() {
  if (USE_DEMO) return;
  await fetch('/api/register/cancel', { method: 'POST' }).catch(() => {});
}

/**
 * Format a "Contact an admin…" message including active admin display names
 * when available (e.g. "No names available. Contact an admin (Anas) for manual registration.").
 * @param {string} prefix - Leading sentence (e.g. 'No names available.').
 * @param {string} [purpose='for manual registration'] - Why the user should contact an admin.
 * @returns {string}
 */
function formatContactAdminMessage(prefix, purpose = 'for manual registration') {
  const admins = Array.isArray(S.adminNames) && S.adminNames.length > 0
    ? ` (${S.adminNames.join(', ')})`
    : '';
  const suffix = purpose ? ` ${purpose}.` : '.';
  return `${prefix} Contact an admin${admins}${suffix}`.trim();
}

/**
 * Ensure any backend or UI error string that mentions contacting an admin
 * includes the active admin display names when known.
 * @param {string} msg - Raw message string.
 * @returns {string}
 */
function withAdminNamesInText(msg) {
  const text = String(msg || '');
  if (!Array.isArray(S.adminNames) || S.adminNames.length === 0) return text;
  const adminsLabel = S.adminNames.join(', ');
  if (text.includes(adminsLabel)) return text;
  return text.replace(
    /contact an admin(?:istrator)?(?!\s*\()/i,
    match => `${match} (${adminsLabel})`
  );
}

/**
 * Refresh the static "contact an admin" copy on the Auth Failed and Register
 * screens whenever S.adminNames is updated.
 */
function updateContactAdminTexts() {
  const authSub = document.querySelector('#screen-auth-failed .auth-sub');
  if (authSub) {
    const admins = Array.isArray(S.adminNames) && S.adminNames.length > 0
      ? ` (${S.adminNames.join(', ')})`
      : '';
    authSub.innerHTML = '';
    authSub.appendChild(document.createTextNode('This card is not registered in the system.'));
    authSub.appendChild(document.createElement('br'));
    authSub.appendChild(document.createTextNode(`Please contact an administrator${admins}.`));
  }
  const regSub = document.querySelector('#register-step-name .register-sub .reveal-inner');
  if (regSub) {
    regSub.textContent = Array.isArray(S.adminNames) && S.adminNames.length > 0
      ? `Select your name — not listed? Contact admin (${S.adminNames.join(', ')})`
      : 'Select your name to get started';
  }
}

/**
 * Fetch the list of approved registrant names from the backend. These names
 * come from the Location column in the source Excel and are
 * stored in the registrants table. Already-registered users are excluded.
 * Also updates S.adminNames from the response.
 * @returns {Promise<string[]>} Alphabetically sorted array of available names.
 */
async function apiGetRegistrants() {
  if (USE_DEMO) {
    await sleep(300); // simulate API latency
    S.adminNames = ['Admin'];
    updateContactAdminTexts();
    return DEMO_REGISTRANTS;
  }
  try {
    const res = await fetch('/api/registrants');
    if (!res.ok) return [];
    const data = await res.json();
    if (Array.isArray(data.admin_names)) {
      S.adminNames = data.admin_names;
      updateContactAdminTexts();
    }
    return data.names || [];
  } catch (_) { return []; }
}

/**
 * Start an admin-initiated manual registration. Unlike the self-service
 * endpoint, this bypasses the registrant name validation and works while
 * an admin session is active.
 * @param {string} name - The display name for the new user.
 * @returns {Promise<Object>} Result with success boolean and optional detail.
 */
async function apiStartAdminRegistration(name) {
  if (USE_DEMO) {
    await sleep(400); // simulate API round-trip
    return { success: true };
  }
  try {
    const res = await fetch('/api/admin/register', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    });
    return await res.json();
  } catch (_) { return { success: false, detail: 'Request failed' }; }
}

/* ============================================================
   Enhancement C: CIRCLE REVEAL NAVIGATION
   Track last click position; set CSS custom properties on the
   target screen so the circle expands from the click origin.
============================================================ */
// Capture click origin so the circle reveal expands from where you tap.
// pointerdown fires earliest and works on touch + mouse.
['pointerdown', 'click'].forEach(evt =>
  document.addEventListener(evt, e => {
    S.lastClickX = e.clientX;
    S.lastClickY = e.clientY;
  })
);

/**
 * Get a screen or overlay element by its logical ID. Checks for both
 * 'screen-{id}' and 'overlay-{id}' element IDs.
 * @param {string} id - The logical screen/overlay identifier (e.g., 'idle', 'device-detail').
 * @returns {HTMLElement|null} The matching DOM element, or null if not found.
 */
function getEl(id) {
  return document.getElementById('screen-' + id)
      || document.getElementById('overlay-' + id);
}

/**
 * Set CSS custom properties --reveal-x and --reveal-y on an element so the
 * circle-reveal clip-path animation expands from the last click position.
 * @param {HTMLElement} el - The screen element to set reveal origin on.
 */
function setRevealOrigin(el) {
  if (S.lastClickX != null) {
    const xPct = ((S.lastClickX / window.innerWidth) * 100).toFixed(1) + '%';
    const yPct = ((S.lastClickY / window.innerHeight) * 100).toFixed(1) + '%';
    el.style.setProperty('--reveal-x', xPct);
    el.style.setProperty('--reveal-y', yPct);
  }
}

/** @type {number|undefined} Timeout handle for hiding the device-detail overlay */
let detailHideTimer;

/**
 * Release DOM focus from whatever input/textarea holds it. Called before a
 * transition or covering overlay opens so the shared on-screen keyboard
 * (keyboard.js) closes via its focusout path instead of staying bound to a
 * field it can no longer see — the keyboard floats above every overlay.
 */
function blurActiveInput() {
  const ae = document.activeElement;
  if (ae && (ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA')) ae.blur();
}

/**
 * Navigate to a different screen or overlay using circle-reveal (screens) or
 * polygon-wipe (overlays) transitions. Handles exit animations on the outgoing
 * screen and entrance animations on the incoming one.
 * @param {string} toId - The logical ID of the target screen or overlay.
 */
function navigate(toId) {
  if (S.screen === toId) return;
  blurActiveInput();

  const fromEl = getEl(S.screen);
  const toEl   = getEl(toId);
  if (!toEl) return;

  const toIsOverlay   = toEl.classList.contains('overlay');
  const fromIsOverlay = fromEl && fromEl.classList.contains('overlay');

  if (toIsOverlay) {
    // Overlays use the polygon wipe — open immediately
    toEl.classList.remove('hidden-left', 'hidden-right');
    toEl.style.display = '';
    if (toEl.id === 'overlay-device-detail') clearTimeout(detailHideTimer);
    requestAnimationFrame(() => requestAnimationFrame(() => {
      toEl.classList.add('visible');
      triggerSplitText(toEl);
    }));
  } else {
    // Set the circle origin on the entering screen, then reveal it
    setRevealOrigin(toEl);
    toEl.style.display = '';
    requestAnimationFrame(() => requestAnimationFrame(() => {
      toEl.classList.add('active');
      triggerSplitText(toEl);
    }));

    // Collapse the exiting screen toward the click point.
    // The reflow between setRevealOrigin and adding .exit is critical:
    // it forces the browser to commit the new origin position at 150%
    // (no visual change) BEFORE the radius transition to 0% begins.
    // Without it, both the position and radius animate simultaneously.
    if (fromEl && !fromIsOverlay) {
      setRevealOrigin(fromEl);
      const exitMs = PERF.lite ? 250 : 1200;
      if (!PERF.lite) {
        void fromEl.offsetHeight;          // force reflow — lock in new origin
      }
      fromEl.classList.add('exit');
      setTimeout(() => fromEl.classList.remove('active', 'exit'), exitMs);
    }
  }

  // Close an overlay when navigating back to a regular screen
  if (fromIsOverlay && !toIsOverlay) {
    const isDetail = fromEl.id === 'overlay-device-detail';
    const hideCls  = isDetail ? 'hidden-right' : 'hidden-left';
    fromEl.classList.add(hideCls);
    setTimeout(() => {
      fromEl.classList.remove('visible', hideCls);
      fromEl.style.display = 'none';
    }, 710);
  }

  S.screen = toId;
  if (toId === 'idle') {
    clearTimeout(S.idleTimer);
    clearInterval(S.cdTimer);
    const inact = document.getElementById('overlay-inactivity');
    if (inact && inact.classList.contains('visible')) {
      inact.classList.remove('visible', 'hidden-left');
      inact.style.display = 'none';
    }
  }
  reportKioskDisplay(toId);
}

/**
 * Tell the Pi which screen the Riverdi is showing so /dashboard Display can poll.
 * Demo mode does not POST. Failures are ignored so navigation never waits.
 * @param {string} [screenId] - Logical screen id; defaults to S.screen.
 */
function reportKioskDisplay(screenId) {
  if (USE_DEMO) return;
  const screen = screenId || S.screen || 'idle';
  fetch('/api/kiosk/display', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ screen }),
  }).catch(() => {});
}

/* ============================================================
   Enhancement E: SPLIT TEXT ANIMATIONS
   Splits text content into individual characters, each wrapped
   in a span with a stagger delay. Re-splits on content change.
============================================================ */
/**
 * Split an element's text content into individual character spans for staggered
 * entrance animations. Each span gets a CSS custom property --i for delay calculation.
 * @param {HTMLElement} el - The element whose text content will be split into characters.
 */
function splitTextIntoChars(el) {
  const text = el.textContent;
  if (!text.trim()) return;
  el.innerHTML = '';
  el.classList.add('split-text');
  [...text].forEach((ch, i) => {
    const span = document.createElement('span');
    span.className = ch === ' ' ? 'split-char space' : 'split-char';
    span.textContent = ch === ' ' ? '\u00A0' : ch;
    span.style.setProperty('--i', i);
    el.appendChild(span);
  });
}

/**
 * Trigger split-text entrance animations on a screen element. The .active class
 * on the parent screen activates the CSS animation via .screen.active .split-char.
 * @param {HTMLElement} screenEl - The screen element that was just navigated to.
 */
function triggerSplitText(screenEl) {
  // The .active class on the parent screen triggers the CSS animation
  // via .screen.active .split-char selector
}

/**
 * Initialize character-split text on the idle screen elements at page load.
 * Splits the headline ("TAP YOUR CARD") and subtitle into individual character spans.
 */
function initSplitText() {
  // Idle headline: "TAP YOUR CARD"
  const idleHeadline = document.querySelector('.idle-headline .reveal-inner');
  if (idleHeadline) splitTextIntoChars(idleHeadline);

  // Idle sub: "to access the equipment locker"
  const idleSub = document.querySelector('.idle-sub .reveal-inner');
  if (idleSub) splitTextIntoChars(idleSub);
}

/**
 * Split the main menu greeting and username text into individual character spans
 * for entrance animations. Called after dynamic content is set in fillMainMenu().
 */
function splitMenuText() {
  const greeting = document.querySelector('.menu-greeting .reveal-inner');
  if (greeting) splitTextIntoChars(greeting);
  const username = document.getElementById('menu-name');
  if (username) splitTextIntoChars(username);
}

/* ============================================================
   Enhancement F: SLOT-MACHINE NUMBER TRANSITIONS
   Wraps each digit in a container that slides out/in when changed.
============================================================ */
/**
 * Update a numeric display with slot-machine style digit transitions. Each digit
 * slides up when its value changes. Initializes the digit DOM structure on first call.
 * @param {HTMLElement} el - The container element for the slot-machine number display.
 * @param {number} newValue - The new numeric value to display.
 */
function updateSlotNumber(el, newValue) {
  const newStr = String(newValue);
  const oldStr = el.dataset.slotValue || '';
  el.dataset.slotValue = newStr;

  // Initialize if empty
  if (!el.querySelector('.slot-digit')) {
    el.innerHTML = '';
    [...newStr].forEach(ch => {
      const digit = document.createElement('span');
      digit.className = 'slot-digit';
      const inner = document.createElement('span');
      inner.className = 'slot-digit-inner';
      inner.textContent = ch;
      digit.appendChild(inner);
      el.appendChild(digit);
    });
    return;
  }

  // Update each digit with animation
  const digits = el.querySelectorAll('.slot-digit');
  [...newStr].forEach((ch, i) => {
    if (i < digits.length) {
      const inner = digits[i].querySelector('.slot-digit-inner');
      if (inner.textContent !== ch) {
        inner.classList.remove('slide-up');
        void inner.offsetWidth; // force reflow
        inner.classList.add('slide-up');
        setTimeout(() => { inner.textContent = ch; }, 175); // halfway through the slide-up CSS transition
      }
    }
  });
}

/* ============================================================
   CLOCK
============================================================ */
/**
 * Update the clock display with the current time (HH:MM) and date (e.g., "SAT, MAR 28").
 * Called once per second via setInterval.
 */
function tickClock() {
  const now = new Date();
  document.getElementById('clock-time').textContent =
    now.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', hour12: false });
  document.getElementById('clock-date').textContent =
    now.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' }).toUpperCase();
}
tickClock();
setInterval(tickClock, 1000);

/* ============================================================
   INACTIVITY TIMER — with slot-machine countdown
============================================================ */
/**
 * Arm (or re-arm) the inactivity timer. After (cdSeconds - cdWarnAt) seconds of
 * no user interaction, the inactivity countdown overlay will appear. Resets on
 * every click, touch, or keydown event.
 */
function armIdle() {
  clearTimeout(S.idleTimer);
  if (S.screen === 'idle') return;
  if (S.updating) return;
  S.idleTimer = setTimeout(showInactivity, (S.cdSeconds - S.cdWarnAt) * 1000);
}

/**
 * Display the inactivity countdown overlay with a slot-machine countdown timer.
 * When the countdown reaches zero, the session ends automatically.
 */
function showInactivity() {
  if (S.updating || S.screen === 'idle') return;
  blurActiveInput();
  dismissSlotOverlay();
  S.prevScreen = S.screen;
  const overlay = document.getElementById('overlay-inactivity');
  overlay.style.display = '';
  let secs = S.cdWarnAt;
  const numEl = document.getElementById('inactivity-num');
  updateSlotNumber(numEl, secs);
  requestAnimationFrame(() => requestAnimationFrame(() => overlay.classList.add('visible')));
  S.cdTimer = setInterval(() => {
    secs--;
    updateSlotNumber(numEl, secs);
    if (secs <= 0) { clearInterval(S.cdTimer); endSession(true); }
  }, 1000);
}

/**
 * Dismiss the inactivity countdown overlay and re-arm the idle timer.
 * Called when the user clicks "Stay" or interacts during the countdown.
 */
function dismissInactivity() {
  clearInterval(S.cdTimer);
  const overlay = document.getElementById('overlay-inactivity');
  if (!overlay.classList.contains('visible')) return;
  overlay.classList.add('hidden-left');
  setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-left');
    overlay.style.display = 'none';
  }, 710);
  if (S.prevScreen && S.screen !== S.prevScreen) S.screen = S.prevScreen;
  armIdle();
}

/** True while a session-touch POST is in flight. */
let sessionTouchInFlight = false;
/** Debounce timer for session-touch (coalesces click+touchstart). */
let sessionTouchTimer = 0;

/**
 * Arm idle locally; ping the server at most once per second.
 */
function onUserActivity() {
  if (S.screen === 'idle') return;
  armIdle();
  if (USE_DEMO || !S.user || sessionTouchInFlight) return;
  if (sessionTouchTimer) return;
  sessionTouchTimer = setTimeout(() => {
    sessionTouchTimer = 0;
    if (!S.user || S.screen === 'idle' || sessionTouchInFlight) return;
    sessionTouchInFlight = true;
    fetch('/api/session/touch', { method: 'POST' })
      .catch(() => {})
      .finally(() => { sessionTouchInFlight = false; });
  }, 1000);
}

document.addEventListener('pointerdown', onUserActivity);
document.addEventListener('keydown', onUserActivity);

/* ============================================================
   AUTH
============================================================ */
/**
 * Handle an NFC card tap event in demo mode. Authenticates the user and navigates
 * to the main menu on success, or shows the auth-failed screen on failure.
 * @returns {Promise<void>}
 */
async function handleTap() {
  if (S.screen !== 'idle') return;
  const result = await apiAuthTap('DEMO_UID_HMAC');
  if (!result.success || !result.user) {
    showAuthFailed();
    return;
  }
  adminSessionActive = false;
  S.user = result.user;
  fillMainMenu(result.user);
  navigate('main-menu');
  armIdle();
}

/**
 * Show the authentication failed screen with an animated progress bar that
 * counts down over 3 seconds before automatically returning to the idle screen.
 */
function showAuthFailed() {
  updateContactAdminTexts();
  apiGetRegistrants();
  navigate('auth-failed');
  const bar = document.getElementById('auth-progress');
  bar.style.transition = 'none';
  bar.style.width = '100%';
  requestAnimationFrame(() => requestAnimationFrame(() => {
    bar.style.transition = 'width 3s linear';
    bar.style.width = '0%';
  }));
  setTimeout(() => navigate('idle'), 3100);
}

/**
 * End the current user session, clear all state, dismiss overlays, and return
 * to the idle screen. Notifies the backend unless the end was triggered by SSE.
 * @param {boolean} [fromTimeout=false] - True if the session ended due to inactivity timeout.
 * @param {boolean} [fromSSE=false] - True if the session end was triggered by an SSE event
 *   (skip backend call to avoid circular notification).
 * @returns {Promise<void>}
 */
async function endSession(fromTimeout = false, fromSSE = false) {
  clearTimeout(S.idleTimer);
  clearInterval(S.cdTimer);
  dismissInactivity();
  dismissSlotOverlay();
  if (!fromSSE) await apiEndSession();
  S.user     = null;
  S.devices  = [];
  S.selected = null;
  S.customSlotCount = 0;
  S.borrowedCount = 0;
  adminSessionActive = false;
  closeAdminPanel();
  hideRegisterDeviceOverlay();
  navigate('idle');
}

/* ============================================================
   MAIN MENU
============================================================ */
/**
 * Populate the main menu screen with the authenticated user's information,
 * including greeting, avatar initials, name badge, and role pill.
 * @param {Object} user - The authenticated user object.
 * @param {number} user.id - User database ID.
 * @param {string} user.name - User's full display name.
 * @param {string} user.role - User role ('admin' or 'user').
 * @param {Object} [sseData] - Optional raw SSE payload with fast borrow stats.
 */
function fillMainMenu(user, sseData) {
  const displayName = (user && user.name) || 'ADMIN';
  if (adminSessionActive) {
    // 5-tap Admin session: the heading stays generic, but the badge names the
    // backend admin whose account records this session's borrows and returns.
    document.getElementById('menu-name').textContent = 'ADMIN';
    document.getElementById('user-avatar').textContent = 'AD';
    document.getElementById('badge-name').textContent =
      displayName.toUpperCase() !== 'ADMIN' ? `ADMIN · as ${displayName}` : 'ADMIN';
  } else {
    document.getElementById('menu-name').textContent =
      displayName.split(' ')[0].toUpperCase();
    const words = displayName.trim().split(/\s+/);
    document.getElementById('user-avatar').textContent =
      words.length > 1
        ? words.map(n => n[0]).join('').toUpperCase()
        : displayName.slice(0, 2).toUpperCase();
    document.getElementById('badge-name').textContent = displayName;
  }
  const pill = document.getElementById('badge-role');
  pill.textContent = user.role === 'admin' ? 'Admin' : 'User';
  pill.className   = 'role-pill' + (user.role === 'admin' ? ' admin' : '');
  // Enhancement E: re-split the dynamic text
  splitMenuText();
  applyLiveBorrowStats(sseData);
  updateMenuBorrowCount();
}

/** @type {Promise<void>|null} In-flight device fetch promise to coalesce concurrent calls */
let borrowCountPromise = null;
/** @type {boolean} True when another refresh was requested while a fetch was already in flight */
let borrowCountDirty = false;

/**
 * Refresh the optional N / M borrowed line on the scan-first main menu.
 * Concurrent calls coalesce with a trailing fetch so rapid tag scans never
 * settle on a device list fetched before the latest tap.
 * @returns {Promise<void>}
 */
async function updateMenuBorrowCount() {
  const el = document.getElementById('menu-borrow-count');
  if (!el) return;
  if (borrowCountPromise) {
    borrowCountDirty = true;
    return borrowCountPromise;
  }
  borrowCountPromise = (async () => {
    try {
      do {
        borrowCountDirty = false;
        try {
          const devices = await apiGetDevices();
          if (!borrowCountDirty) {
            S.devices = devices;
            setMenuBorrowCount(devices);
          }
        } catch (_) { /* leave the last count */ }
      } while (borrowCountDirty);
    } finally {
      borrowCountPromise = null;
    }
  })();
  return borrowCountPromise;
}

/**
 * Write the main-menu "N / M borrowed" line from an already-fetched list or cached count.
 * @param {Array<Object>} [devices] - Device list from the API.
 */
function setMenuBorrowCount(devices) {
  const el = document.getElementById('menu-borrow-count');
  if (!el) return;
  const n = Array.isArray(devices)
    ? devices.filter(d => d.borrower_name === 'You').length
    : S.borrowedCount;
  S.borrowedCount = n;
  el.textContent = `${n} / ${S.maxBorrows} borrowed`;
  el.classList.toggle('at-limit', n >= S.maxBorrows);
}

/**
 * Apply live borrow count and limit from an SSE payload without waiting for GET /api/devices.
 * @param {Object} [data] - SSE payload (auth_success or device_action).
 * @returns {boolean} True if borrowed_count was present in the payload.
 */
function applyLiveBorrowStats(data) {
  if (!data || typeof data !== 'object') return false;
  if (typeof data.max_borrows === 'number' && data.max_borrows >= 1) {
    S.maxBorrows = Math.floor(data.max_borrows);
  }
  if (typeof data.borrowed_count === 'number' && data.borrowed_count >= 0) {
    S.borrowedCount = Math.floor(data.borrowed_count);
    const el = document.getElementById('menu-borrow-count');
    if (el) {
      el.textContent = `${S.borrowedCount} / ${S.maxBorrows} borrowed`;
      el.classList.toggle('at-limit', S.borrowedCount >= S.maxBorrows);
    }
    return true;
  }
  return false;
}

/**
 * After a sticker auto-intent, refresh an open grid or detail overlay so the
 * UI matches locker state. Successful returns show the slot overlay instead
 * of a toast.
 * @param {Object} data - SSE device_action payload.
 * @returns {Promise<void>}
 */
async function refreshAfterDeviceAction(data) {
  applyLiveBorrowStats(data);
  await updateMenuBorrowCount();
  const devices = S.devices || [];
  const detailOpen = S.screen === 'device-detail';
  const gridScreen = detailOpen ? S.prevScreen : S.screen;
  if (gridScreen === 'borrow') {
    setLockerBadge(devices);
    buildGrid('borrow-grid', devices, 'borrow');
  } else if (gridScreen === 'return') {
    const mine = devices.filter(d => d.borrower_name === 'You').length;
    document.getElementById('return-badge').textContent =
      `${mine} item${mine !== 1 ? 's' : ''} to return`;
    buildGrid('return-grid', devices, 'return');
  }
  if (detailOpen && S.selected) {
    const updated = devices.find(d => d.id === S.selected.id);
    if (updated) openDetail(updated, S.mode);
  }
}

/**
 * Re-arm the kiosk inactivity UI after a tag tap (backend touch() is not enough).
 */
function keepSessionAliveFromTag() {
  dismissInactivity();
  armIdle();
  if (!USE_DEMO && S.user) {
    fetch('/api/session/touch', { method: 'POST' }).catch(() => {});
  }
}

/* ============================================================
   DEVICE GRID — locker availability overlay and return screen
============================================================ */
/**
 * Count locker devices that are in the cabinet vs borrowed out.
 * Maintenance rows are neither.
 * @param {Array<Object>} devices - Device list from the API.
 * @returns {{inCount: number, outCount: number}}
 */
function lockerInOutCounts(devices) {
  let inCount = 0;
  let outCount = 0;
  for (const d of devices) {
    if (d.status === 'available') inCount += 1;
    else if (d.status === 'borrowed') outCount += 1;
  }
  return { inCount, outCount };
}

/**
 * Set the locker overlay badge to "N in · M out".
 * @param {Array<Object>} devices - Device list from the API.
 */
function setLockerBadge(devices) {
  const { inCount, outCount } = lockerInOutCounts(devices);
  document.getElementById('borrow-badge').textContent =
    `${inCount} in · ${outCount} out`;
}

/**
 * Open the locker availability overlay, fetch devices, show in/out counts,
 * and build the card grid. Screen-pick borrow remains available on a card.
 * @returns {Promise<void>}
 */
async function openBorrow() {
  navigate('borrow');
  const devices = await apiGetDevices();
  S.devices = devices;
  setLockerBadge(devices);
  setMenuBorrowCount(devices);
  buildGrid('borrow-grid', devices, 'borrow');
}

/**
 * Open the return screen, fetch the current device list from the API, update
 * the return count badge, and build the device card grid.
 * @returns {Promise<void>}
 */
async function openReturn() {
  navigate('return');
  const devices = await apiGetDevices();
  S.devices = devices;
  const mine = devices.filter(d => d.borrower_name === 'You').length;
  document.getElementById('return-badge').textContent =
    `${mine} item${mine !== 1 ? 's' : ''} to return`;
  setMenuBorrowCount(devices);
  buildGrid('return-grid', devices, 'return');
}

/**
 * Allow only local photo paths under images/. Catalog names never become
 * javascript: URLs or HTML.
 * @param {string|null|undefined} raw
 * @returns {string}
 */
function safeKioskImagePath(raw) {
  if (!raw || typeof raw !== 'string') return '';
  const path = raw.trim().replace(/\\/g, '/');
  if (!path || path.includes('..') || path.includes(':') || path.startsWith('//')) {
    return '';
  }
  const bare = path.replace(/^\/+/, '');
  if (!bare.startsWith('images/')) return '';
  return path;
}

/* ============================================================
   CALIBRATION STATE — badge and warning when due/overdue (borrow allowed)
============================================================ */
/**
 * Days until a device's calibration date (negative when overdue), or null
 * when there is no usable date. Trusts the API's calibration_days_left;
 * falls back to the ISO calibration_due string for demo data.
 * @param {Object} dev - Device record from the API or DEMO_DEVICES.
 * @returns {number|null}
 */
function calDaysLeft(dev) {
  if (typeof dev.calibration_days_left === 'number') return dev.calibration_days_left;
  if (!dev.calibration_due) return null;
  const due = new Date(`${String(dev.calibration_due).slice(0, 10)}T00:00:00`);
  if (Number.isNaN(due.getTime())) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  return Math.round((due - today) / 86400000);
}

/**
 * Calibration state for a device: 'ok' | 'due_soon' | 'due' | 'overdue',
 * or null when no date is set. Trusts the API's calibration_state;
 * falls back to computing from the due date (demo data).
 * @param {Object} dev - Device record.
 * @returns {string|null}
 */
function calState(dev) {
  if (typeof dev.calibration_state === 'string') return dev.calibration_state;
  const n = calDaysLeft(dev);
  if (n === null) return null;
  if (n < 0) return 'overdue';
  if (n === 0) return 'due';
  const warn = Number.isInteger(window.SMART_LOCKER_CAL_WARN_DAYS)
    ? window.SMART_LOCKER_CAL_WARN_DAYS : 14;
  return n <= warn ? 'due_soon' : 'ok';
}

/**
 * Whether calibration blocks a borrow of this device (always false: due/overdue
 * devices now warn instead of blocking loans).
 * @param {Object} dev - Device record.
 * @returns {boolean}
 */
function calBlocked(dev) {
  return false;
}

/**
 * Human-readable calibration warning/note for a device, or null when ok/unset.
 * Trusts the API's calibration_warning; falls back to computing from the due date.
 * @param {Object} dev - Device record.
 * @returns {string|null}
 */
function calWarningText(dev) {
  if (!dev) return null;
  if (typeof dev.calibration_warning === 'string' && dev.calibration_warning) {
    return dev.calibration_warning;
  }
  const state = calState(dev);
  const n = calDaysLeft(dev);
  const dueStr = dev.calibration_due ? String(dev.calibration_due).slice(0, 10) : '';
  if (state === 'overdue' && n !== null) {
    return `Warning: Calibration is overdue by ${-n} day(s) (due ${dueStr}).`;
  }
  if (state === 'due') {
    return `Warning: Calibration is due today (${dueStr}).`;
  }
  if (state === 'due_soon' && n !== null) {
    return `Note: Calibration is due in ${n} day(s) (${dueStr}).`;
  }
  return null;
}

/**
 * Short badge text for a device's calibration state, or null when the
 * card shows no badge.
 * @param {Object} dev - Device record.
 * @returns {string|null}
 */
function calBadgeText(dev) {
  const state = calState(dev);
  const n = calDaysLeft(dev);
  if (state === 'due_soon') return n === null ? 'CAL SOON' : `CAL ${n}d`;
  if (state === 'due') return 'CAL DUE';
  if (state === 'overdue') return 'CAL OVERDUE';
  return null;
}

function buildCardImgPlaceholder(slotLabel) {
  const ph = document.createElement('div');
  ph.className = 'card-img-placeholder';
  ph.innerHTML =
    '<svg viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>';
  const slotSpan = document.createElement('span');
  slotSpan.textContent = slotLabel;
  ph.appendChild(slotSpan);
  return ph;
}

/**
 * Build one locker card with textContent / setAttribute (no catalog HTML).
 * @param {Object} dev
 * @param {string} cls
 * @param {string} statusCls
 * @param {string} statusTxt
 * @param {string} slotLabel
 * @returns {HTMLElement}
 */
function buildDeviceCardEl(dev, cls, statusCls, statusTxt, slotLabel) {
  const card = document.createElement('div');
  card.className = cls;

  const cardImage = document.createElement('div');
  cardImage.className = 'card-image';
  const imgPath = safeKioskImagePath(dev.image_path);

  if (imgPath) {
    const reveal = document.createElement('div');
    reveal.className = 'card-hover-reveal';
    const revealImg = document.createElement('div');
    revealImg.className = 'card-hover-reveal-img';
    revealImg.style.backgroundImage = `url("${imgPath.replace(/"/g, '\\"')}")`;
    const revealIcon = document.createElement('div');
    revealIcon.className = 'card-hover-icon';
    revealIcon.innerHTML =
      '<svg viewBox="0 0 24 24"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>';
    reveal.appendChild(revealImg);
    reveal.appendChild(revealIcon);

    const img = document.createElement('img');
    img.onerror = () => {
      img.remove();
      reveal.remove();
      cardImage.appendChild(buildCardImgPlaceholder(slotLabel));
    };
    img.src = imgPath;
    img.alt = dev.name || '';
    img.loading = 'lazy';
    cardImage.appendChild(img);
    cardImage.appendChild(reveal);
  } else {
    cardImage.appendChild(buildCardImgPlaceholder(slotLabel));
  }

  const slotEl = document.createElement('div');
  slotEl.className = 'card-slot';
  slotEl.textContent = slotLabel;
  const statusEl = document.createElement('div');
  statusEl.className = `card-status ${statusCls}`;
  statusEl.textContent = statusTxt;
  cardImage.appendChild(slotEl);
  cardImage.appendChild(statusEl);

  const calText = calBadgeText(dev);
  if (calText) {
    const calEl = document.createElement('div');
    calEl.className = `card-cal ${calState(dev)}`;
    calEl.textContent = calText;
    cardImage.appendChild(calEl);
  }

  const body = document.createElement('div');
  body.className = 'card-body';
  const nameEl = document.createElement('div');
  nameEl.className = 'card-name';
  nameEl.textContent = dev.name || '';
  body.appendChild(nameEl);
  if (dev.pm_number) {
    const pmEl = document.createElement('div');
    pmEl.className = 'card-pm';
    pmEl.textContent = dev.pm_number;
    body.appendChild(pmEl);
  }
  const typeEl = document.createElement('div');
  typeEl.className = 'card-type';
  typeEl.textContent = dev.device_type || '';
  body.appendChild(typeEl);

  card.appendChild(cardImage);
  card.appendChild(body);
  return card;
}

/**
 * Build the device card grid for either borrow or return mode. Creates card DOM
 * elements sorted by locker slot, sets up IntersectionObserver for scroll-triggered
 * entrance animations, scroll parallax on card images, and mouse hover parallax.
 * @param {string} gridId - The DOM ID of the grid container element.
 * @param {Array<Object>} devices - Array of device objects from the API.
 * @param {string} mode - Either 'borrow' or 'return', controls card styling and behavior.
 */
function buildGrid(gridId, devices, mode) {
  const grid   = document.getElementById(gridId);
  grid.innerHTML = '';

  // Disconnect previous observer if any
  if (grid._scrollObs) { grid._scrollObs.disconnect(); grid._scrollObs = null; }

  // Sort by locker slot number; devices without a slot assignment sort last
  const sorted = [...devices].sort((a, b) => (a.locker_slot ?? Infinity) - (b.locker_slot ?? Infinity));

  const scrollRoot = grid.closest('.grid-wrapper');
  let cardObserver = null;
  if (!PERF.lite) {
    cardObserver = new IntersectionObserver((entries) => {
      entries.forEach(entry => {
        if (entry.isIntersecting) {
          entry.target.classList.add('in');
          entry.target.classList.remove('out-up');
        } else {
          // Card scrolled out of view — determine direction
          if (entry.boundingClientRect.top < entry.rootBounds.top) {
            entry.target.classList.add('out-up');
            entry.target.classList.remove('in');
          } else {
            entry.target.classList.remove('in', 'out-up');
          }
        }
      });
    }, { root: scrollRoot, threshold: 0.15, rootMargin: '40px 0px' });
    grid._scrollObs = cardObserver;
  }

  // Scroll/mouse parallax on card images is pointer-driven eye-candy that
  // forces a getBoundingClientRect() per card per frame. Skip it entirely on
  // the touch kiosk (no pointer) and in lite mode (too costly) — the cards
  // still get click handling below. Lite skips the observer too.
  const fancy = canHover && !PERF.lite;

  // Scroll parallax: shift card images based on scroll position
  const parallaxCards = [];
  /**
   * Recalculate scroll-based parallax offsets for all card images in the grid.
   * Shifts each image vertically based on its distance from the viewport center.
   */
  function onGridScroll() {
    const wrapRect = scrollRoot.getBoundingClientRect();
    const centerY = wrapRect.top + wrapRect.height / 2;
    for (const { card, img } of parallaxCards) {
      const cardRect = card.getBoundingClientRect();
      const cardCenterY = cardRect.top + cardRect.height / 2;
      // Normalized offset: -1 (top) to +1 (bottom) relative to viewport center
      const offset = (cardCenterY - centerY) / (wrapRect.height / 2);
      const yShift = offset * -14; // max ±14px vertical shift
      img.style.transform = `scale(1.12) translateY(${yShift}px)`;
    }
    grid._rafId = null;
  }
  if (fancy) {
    scrollRoot.addEventListener('scroll', () => {
      if (!grid._rafId) grid._rafId = requestAnimationFrame(onGridScroll);
    }, { passive: true });
  }

  sorted.forEach((dev, i) => {
    const avail = dev.status === 'available';
    const mine  = dev.borrower_name === 'You';
    const maint = dev.status === 'maintenance';

    let cls = 'device-card';
    if (mode === 'borrow') cls += avail ? ' available' : ' unavailable';
    else                   cls += mine  ? ' mine'      : ' unavailable';

    let statusCls, statusTxt;
    if      (mine)  { statusCls = 'mine-tag';  statusTxt = 'YOURS'; }
    else if (avail) { statusCls = 'available'; statusTxt = 'IN';    }
    else if (maint) { statusCls = 'maint';     statusTxt = 'MAINT'; }
    else            { statusCls = 'in-use';    statusTxt = 'OUT';   }

    const slotLabel = `S${String(dev.locker_slot ?? 0).padStart(2, '0')}`;
    const card = buildDeviceCardEl(dev, cls, statusCls, statusTxt, slotLabel);

    if (cardObserver) cardObserver.observe(card);
    else card.classList.add('in');

    // Track for scroll parallax + mouse parallax on hover (pointer-only eye-candy)
    const cardImg = card.querySelector('.card-image img');
    if (fancy && cardImg) {
      parallaxCards.push({ card, img: cardImg });
      card.addEventListener('mousemove', e => {
        if (PERF.lite) return;           // runtime downgrade — stop applying transforms
        const rect = card.getBoundingClientRect();
        const x = (e.clientX - rect.left) / rect.width - 0.5;
        const y = (e.clientY - rect.top) / rect.height - 0.5;
        cardImg.style.transform = `scale(1.15) translate(${x * -14}px, ${y * -14}px)`; // ±14px parallax shift opposite to cursor
      });
      card.addEventListener('mouseleave', () => {
        // Restore to scroll-parallax transform
        cardImg.style.transform = '';
        if (!grid._rafId) grid._rafId = requestAnimationFrame(onGridScroll);
      });
    }

    card.addEventListener('click', () => { openDetail(dev, mode); });
    grid.appendChild(card);
  });

  // Trigger initial parallax positioning (full mode only)
  if (fancy) requestAnimationFrame(onGridScroll);
}

/* ============================================================
   DEVICE DETAIL OVERLAY
============================================================ */
/**
 * Open the device detail overlay with full information about a device. Populates
 * all detail fields (name, PM, type, serial, image, status, description) and configures
 * the confirm button based on device availability and current mode.
 * @param {Object} dev - The device object to display details for.
 * @param {string} mode - Either 'borrow' or 'return', determines confirm button behavior.
 */
/**
 * Generation counter for detail-pane photo loads. Each openDetail bumps it;
 * a slow img.onerror from a previously viewed device checks its captured
 * generation and bails out instead of flipping the current placeholder.
 * @type {number}
 */
let detailImgGen = 0;

function openDetail(dev, mode) {
  S.selected   = dev;
  S.mode       = mode;
  // Re-opening while detail is already up must keep the grid id. Otherwise a
  // sticker refresh sets prevScreen to device-detail, later taps skip the grid,
  // and closeDetail restores a hidden overlay as the current screen.
  if (S.screen !== 'device-detail') {
    S.prevScreen = S.screen;
  }

  const avail = dev.status === 'available';
  const mine  = dev.borrower_name === 'You';
  const maint = dev.status === 'maintenance';
  const slot  = `S${String(dev.locker_slot ?? 0).padStart(2, '0')}`;

  document.getElementById('detail-slot-tag').textContent =
    `SLOT ${String(dev.locker_slot ?? 0).padStart(2, '0')}`;
  document.getElementById('detail-name').textContent    = dev.name;
  document.getElementById('detail-pm').textContent      = dev.pm_number || '—';
  document.getElementById('detail-type').textContent    = dev.device_type;
  document.getElementById('detail-serial').textContent  = dev.serial_number;
  document.getElementById('detail-img-slot').textContent = slot;
  const statusEl = document.getElementById('detail-status');
  statusEl.textContent =
    maint ? 'Under Maintenance' : avail ? 'Available' : mine ? 'Borrowed by You' : 'In Use';
  // Color-code the status: cyan for yours, green for available, amber for maintenance
  statusEl.style.color =
    mine ? 'var(--info)' : avail ? 'var(--success)' : maint ? 'var(--warning)' : 'var(--text-muted)';

  const calRow  = document.getElementById('detail-calibration-row');
  const calEl   = document.getElementById('detail-calibration');
  const calS    = calState(dev);
  const calDays = calDaysLeft(dev);
  if (dev.calibration_due && calS) {
    const suffix = calDays === null   ? ''
                 : calS === 'overdue' ? `${-calDays}d overdue`
                 : calS === 'due'     ? 'due today'
                 : calS === 'due_soon' ? `in ${calDays}d`
                 : '';
    calEl.textContent = dev.calibration_due + (suffix ? ` (${suffix})` : '');
    calEl.className = `meta-value cal-${calS}`;
    calRow.className = `detail-meta-row cal-row-${calS}`;
  } else {
    calRow.className = 'detail-meta-row hidden';
  }
  document.getElementById('detail-desc').textContent    =
    dev.description || 'No description available.';

  const imgPath     = safeKioskImagePath(dev.image_path);
  const imgPane     = document.getElementById('detail-img-pane');
  const placeholder = document.getElementById('detail-img-placeholder');
  const existingImg = imgPane.querySelector('img');
  if (existingImg) existingImg.remove();
  // Invalidate any in-flight error from a previously opened device, even
  // when the new device has no photo of its own.
  const imgGen = ++detailImgGen;
  if (imgPath) {
    placeholder.classList.add('hidden');
    const img = document.createElement('img');
    img.onerror = () => {
      if (imgGen !== detailImgGen) return; // stale callback — a newer openDetail won
      img.remove();
      placeholder.classList.remove('hidden');
    };
    img.src = imgPath;
    img.alt = dev.name || '';
    imgPane.appendChild(img);
  } else {
    placeholder.classList.remove('hidden');
  }

  const borrowerRow = document.getElementById('detail-borrower-row');
  if (dev.borrower_name && !mine) {
    document.getElementById('detail-borrower-name').textContent = dev.borrower_name;
    borrowerRow.classList.remove('hidden');
  } else {
    borrowerRow.classList.add('hidden');
  }

  const btn = document.getElementById('confirm-btn');
  btn.className = 'confirm-btn';
  if (mode === 'borrow') {
    const myBorrows = S.devices.length
      ? S.devices.filter(d => d.borrower_name === 'You').length
      : S.borrowedCount;
    if (avail && myBorrows >= S.maxBorrows) {
      btn.textContent = `Borrow Limit (${myBorrows}/${S.maxBorrows})`;
      btn.classList.add('disabled');
    } else if (avail) {
      const warnCal = calS === 'due' || calS === 'overdue';
      btn.textContent = warnCal
        ? 'Confirm Borrow (Calibration Warning)'
        : 'Confirm Borrow';
      btn.classList.add('do-borrow');
      if (warnCal) btn.classList.add('cal-warn');
    }
    else if (maint) { btn.textContent = 'Under Maintenance'; btn.classList.add('disabled'); }
    else            { btn.textContent = 'Already Borrowed';  btn.classList.add('disabled'); }
  } else {
    if (mine)       { btn.textContent = 'Confirm Return';    btn.classList.add('do-return'); }
    else if (avail) { btn.textContent = 'Not Borrowed';      btn.classList.add('disabled'); }
    else            { btn.textContent = 'Not Your Device';   btn.classList.add('disabled'); }
  }

  navigate('device-detail');
}

/**
 * Close the device detail overlay with a slide-right exit animation and restore
 * the previous screen (borrow or return grid). Lite fades with opacity only, so
 * hidden-right (and a shorter hide) must drop hit-testing before display:none.
 */
function closeDetail() {
  const overlay = document.getElementById('overlay-device-detail');
  clearTimeout(detailHideTimer);
  overlay.classList.add('hidden-right');
  const hideMs = PERF.lite ? 220 : 710;
  detailHideTimer = setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-right');
    overlay.style.display = 'none';
    detailHideTimer = undefined;
  }, hideMs);
  S.screen = S.prevScreen || (S.mode === 'return' ? 'return' : 'borrow');
  reportKioskDisplay(S.screen);
}

/**
 * Execute the borrow or return action for the currently selected device. Disables
 * the button during the request. Successful borrows and returns show the full-screen
 * slot confirmation overlay; failures show a toast. Then refreshes the grid.
 * @returns {Promise<void>}
 */
async function confirmAction() {
  const btn = document.getElementById('confirm-btn');
  if (btn.classList.contains('disabled')) return;

  btn.textContent = '\u2026';
  btn.classList.add('disabled');

  const dev = S.selected;
  const result = S.mode === 'borrow'
    ? await apiBorrow(dev.id)
    : await apiReturn(dev.id);

  const wasReturn = S.mode === 'return';
  closeDetail();
  if (result.success) {
    const cached = S.devices.find(d => d.id === dev.id);
    if (cached) {
      if (wasReturn) {
        cached.status = 'available';
        cached.borrower_name = null;
      } else {
        cached.status = 'borrowed';
        cached.borrower_name = 'You';
      }
      setMenuBorrowCount(S.devices);
    }
    if (wasReturn) {
      showSlotOverlay(result.device_name || dev.name, result.locker_slot ?? dev.locker_slot, {
        pm_number: result.pm_number ?? dev.pm_number,
      });
    } else {
      showBorrowOverlay({
        ...dev,
        ...result,
        device_name: result.device_name || dev.name,
        pm_number: result.pm_number ?? dev.pm_number,
        locker_slot: result.locker_slot ?? dev.locker_slot,
        calibration_state: result.calibration_state ?? calState(dev),
        calibration_warning: result.calibration_warning ?? calWarningText(dev),
      });
    }
  } else {
    showToast(result.message, 'error');
  }

  if (S.mode === 'borrow') openBorrow();
  else                     openReturn();
}

/* ============================================================
   TOAST NOTIFICATION
============================================================ */
/** @type {number|undefined} Timeout handle for auto-hiding the active toast */
let toastTimer;
/**
 * Display a temporary toast notification message at the bottom of the screen.
 * Automatically hides after 3.2 seconds. Consecutive calls reset the timer.
 * @param {string} msg - The message text to display.
 * @param {string} [type=''] - Optional CSS modifier class ('success' or 'error').
 */
function showToast(msg, type = '') {
  const el = document.getElementById('toast');
  clearTimeout(toastTimer);
  el.textContent = msg;
  el.className = `show${type ? ' toast-' + type : ''}`;
  toastTimer = setTimeout(() => { el.className = ''; }, 3200); // 3.2s display duration
}

/* ============================================================
   ACTION SLOT OVERLAY — confirm borrow or return with locker slot
============================================================ */
/** @type {number|undefined} Timeout handle for auto-hiding the slot overlay */
let slotOverlayTimer;
/** @type {number|undefined} Timeout handle for the hide animation */
let slotHideTimer;

/**
 * Show a full-screen overlay with the device name, PM ID, locker slot, and optional
 * calibration warning after a successful borrow or return (NFC sticker tap or
 * touch confirm). Two-step Return -> Borrow: in return mode the hint invites the
 * signed-in user to tap the device tag again to borrow the unit under their name;
 * a follow-up borrow action reuses this overlay and updates it in place to
 * BORROWED (green badge, "Take from slot", calibration warning when present).
 * @param {string} name - Device display name.
 * @param {number|null|undefined} slot - Physical locker slot, if assigned.
 * @param {Object} [opts={}] - Action options: action ('borrow'|'return'), pm_number,
 *   calibration_warning, calibration_state.
 */
function showSlotOverlay(name, slot, opts = {}) {
  const overlay = document.getElementById('overlay-slot');
  if (!overlay) return;
  blurActiveInput();
  const isBorrow = opts.action === 'borrow';

  const badgeEl = document.getElementById('slot-action-badge');
  if (badgeEl) {
    badgeEl.textContent = isBorrow ? 'BORROWED' : 'RETURNED';
    badgeEl.className = 'slot-return-label slot-action-badge ' + (isBorrow ? 'borrow' : 'return');
  }

  document.getElementById('slot-return-name').textContent = name || 'Device';

  const pmEl = document.getElementById('slot-device-pm');
  if (pmEl) {
    if (typeof opts.pm_number === 'string' && opts.pm_number.trim()) {
      pmEl.textContent = opts.pm_number;
      pmEl.classList.remove('hidden');
    } else {
      pmEl.textContent = '—';
      pmEl.classList.add('hidden');
    }
  }

  const putEl = document.getElementById('slot-return-put');
  const numEl = document.getElementById('slot-return-num');
  if (slot != null) {
    putEl.textContent = isBorrow ? 'Take from slot' : 'Put in slot';
    putEl.style.display = '';
    numEl.style.display = '';
    numEl.className = 'slot-return-number ' + (isBorrow ? 'borrow' : 'return');
    const prevSlotStr = numEl.dataset.slotValue || '';
    const nextSlotStr = String(slot);
    if (
      overlay.classList.contains('visible') &&
      !overlay.classList.contains('hidden-left') &&
      !PERF.lite &&
      prevSlotStr &&
      prevSlotStr.length === nextSlotStr.length
    ) {
      updateSlotNumber(numEl, prevSlotStr);
      updateSlotNumber(numEl, slot);
    } else {
      numEl.dataset.slotValue = nextSlotStr;
      numEl.textContent = nextSlotStr;
    }
  } else {
    putEl.style.display = 'none';
    numEl.style.display = 'none';
    delete numEl.dataset.slotValue;
  }

  const calEl = document.getElementById('slot-cal-warning');
  if (calEl) {
    if (isBorrow && opts.calibration_warning) {
      calEl.textContent = opts.calibration_warning;
      const stateCls = opts.calibration_state ? ' cal-' + opts.calibration_state : '';
      calEl.className = 'slot-cal-warning' + stateCls;
    } else {
      calEl.textContent = '';
      calEl.className = 'slot-cal-warning hidden';
    }
  }

  // Two-step Return -> Borrow: with an active session, tapping the device tag
  // a second time borrows the just-returned unit under that user's name.
  const hintEl = document.getElementById('slot-return-hint');
  if (hintEl) {
    hintEl.textContent = !isBorrow && S.user
      ? 'Tap device tag again to borrow under your name · or tap anywhere to continue'
      : 'Tap anywhere to continue';
  }

  clearTimeout(slotOverlayTimer);
  clearTimeout(slotHideTimer);
  slotHideTimer = undefined;
  overlay.classList.remove('hidden-left');
  overlay.style.display = '';
  if (overlay.classList.contains('visible')) {
    overlay.classList.add('visible');
  } else {
    requestAnimationFrame(() => requestAnimationFrame(() => overlay.classList.add('visible')));
  }
  slotOverlayTimer = setTimeout(dismissSlotOverlay, 4000);
}

/**
 * Show the full-screen confirmation overlay for a borrowed device.
 * @param {Object} [data={}] - Borrow response or SSE device_action payload.
 */
function showBorrowOverlay(data = {}) {
  showSlotOverlay(
    data.device_name || data.name,
    data.locker_slot ?? data.slot,
    {
      action: 'borrow',
      pm_number: data.pm_number,
      calibration_warning: data.calibration_warning,
      calibration_state: data.calibration_state,
    }
  );
}

/**
 * Hide the action-slot overlay. Safe to call when it is already hidden.
 */
function dismissSlotOverlay() {
  clearTimeout(slotOverlayTimer);
  clearTimeout(slotHideTimer);
  slotHideTimer = undefined;
  const overlay = document.getElementById('overlay-slot');
  if (!overlay || overlay.style.display === 'none') return;
  if (!overlay.classList.contains('visible')) {
    overlay.style.display = 'none';
    return;
  }
  overlay.classList.add('hidden-left');
  const hideMs = PERF.lite ? 200 : 710;
  slotHideTimer = setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-left');
    overlay.style.display = 'none';
    slotHideTimer = undefined;
  }, hideMs);
}

/* ============================================================
   CUSTOM CURSOR — Enhancement D: glow on interactive elements
============================================================ */
const cursorDot  = document.getElementById('cursor');
const cursorRing = document.getElementById('cursor-ring');
let mx = 0, my = 0, rx = 0, ry = 0;
let ringRunning = false;

/**
 * Animate the cursor ring to follow the cursor dot with an eased lag.
 * Self-suspending: the rAF loop stops once the ring has caught up to the dot
 * (instead of running at 60fps forever) and is restarted on the next
 * mousemove. Bails permanently if lite mode is enabled at runtime.
 */
function animRing() {
  if (PERF.lite) { ringRunning = false; return; } // runtime downgrade — stop
  rx += (mx - rx) * 0.13; // 0.13 = easing factor — lower values increase lag
  ry += (my - ry) * 0.13;
  cursorRing.style.left = rx + 'px';
  cursorRing.style.top  = ry + 'px';
  // Keep going only until the ring has visually settled on the dot.
  if (Math.abs(mx - rx) > 0.5 || Math.abs(my - ry) > 0.5) {
    requestAnimationFrame(animRing);
  } else {
    ringRunning = false;
  }
}

/**
 * Wire up the custom cursor (dot + trailing ring + hover glow). Only invoked
 * on hover-capable, non-lite devices — the touch kiosk and lite mode use the
 * native/no cursor, so none of this work runs there.
 */
function initCursor() {
  document.addEventListener('mousemove', e => {
    mx = e.clientX; my = e.clientY;
    cursorDot.style.left = mx + 'px';
    cursorDot.style.top  = my + 'px';

    // Detect hovering over interactive elements
    const target = e.target.closest('button, .action-btn, .device-card, .confirm-btn, .stay-btn, a');
    if (target) {
      cursorDot.classList.add('hovering');
      cursorRing.classList.add('hovering');
    } else {
      cursorDot.classList.remove('hovering');
      cursorRing.classList.remove('hovering');
    }

    // Resume the eased ring follow if it had settled/suspended.
    if (!ringRunning && !PERF.lite) { ringRunning = true; requestAnimationFrame(animRing); }
  });
}

if (canHover && !PERF.lite) initCursor();

/* ============================================================
   Enhancement D: MAGNETIC HOVER (back / close / stay / confirm)
   Main-menu Locker / Return / End Session tiles are CSS-only hover.
============================================================ */
/**
 * Initialize magnetic hover on back, close, stay, and confirm buttons.
 * Main-menu `.action-btn` tiles (Locker / Return / End Session) stay CSS-only:
 * per-mousemove getBoundingClientRect plus a 0.4s transform transition made
 * hover feel late on a mouse.
 */
function initMagneticHover() {
  document.querySelectorAll('.back-btn, .detail-close, .stay-btn, .confirm-btn').forEach(btn => {
    btn.addEventListener('mousemove', e => {
      if (PERF.lite) return;             // runtime downgrade — stop applying transforms
      const rect = btn.getBoundingClientRect();
      const x = e.clientX - rect.left - rect.width / 2;
      const y = e.clientY - rect.top - rect.height / 2;
      btn.style.transform = `translate(${x * 0.18}px, ${y * 0.18}px)`; // 0.18 = stronger magnetic effect for standalone buttons
    });
    btn.addEventListener('mouseleave', () => {
      btn.style.transform = '';
    });
  });
}

/* ============================================================
   SEAMLESS MARQUEE — clone track to fill any viewport width
============================================================ */
/**
 * Initialize the seamless infinite marquee by cloning the track element enough
 * times to fill the viewport width plus one extra copy for seamless looping.
 * Re-populates on window resize.
 */
function initMarquee() {
  const bar = document.querySelector('.marquee-bar');
  if (!bar) return;
  const original = bar.querySelector('.marquee-track');
  if (!original) return;

  /**
   * Calculate and create the necessary number of track clones to ensure seamless
   * scrolling across the current viewport width. Removes previous clones first.
   */
  function populate() {
    // Remove previous clones
    bar.querySelectorAll('.marquee-track[aria-hidden]').forEach(c => c.remove());
    // Measure one copy vs the container
    const trackW = original.offsetWidth;
    const barW   = bar.offsetWidth;
    if (!trackW) return;
    // Need enough copies so content >= barW + trackW (one scrolling out + rest filling)
    const copies = Math.ceil(barW / trackW) + 1;
    for (let i = 0; i < copies; i++) {
      const clone = original.cloneNode(true);
      clone.setAttribute('aria-hidden', 'true');
      bar.appendChild(clone);
    }
  }

  populate();
  window.addEventListener('resize', populate);
}

/* ============================================================
   REGISTRATION FLOW
============================================================ */
/** @type {number|null} Interval handle for the registration countdown timer (60s) */
let registerCountdownTimer = null;
/** @type {number|null} Timeout that returns to idle after register success/fail. */
let afterRegisterTimer = null;

/**
 * Cancel the delayed return-to-idle after registration.
 */
function clearAfterRegisterTimer() {
  if (afterRegisterTimer !== null) {
    clearTimeout(afterRegisterTimer);
    afterRegisterTimer = null;
  }
}

/**
 * Schedule return-to-idle after a registration outcome. Replaces any prior wait.
 * @param {number} ms - Delay in milliseconds.
 */
function scheduleAfterRegistration(ms) {
  clearAfterRegisterTimer();
  afterRegisterTimer = setTimeout(() => {
    afterRegisterTimer = null;
    navigateAfterRegistration();
  }, ms);
}

/**
 * Show a specific step in the registration flow, hiding all other steps.
 * Re-triggers the CSS entrance animation on the revealed step.
 * @param {string} stepId - The DOM ID of the registration step element to show.
 */
function showRegisterStep(stepId) {
  document.querySelectorAll('.register-step').forEach(el => el.classList.add('hidden'));
  const step = document.getElementById(stepId);
  if (step) {
    step.classList.remove('hidden');
    // Re-trigger entrance animation
    step.style.animation = 'none';
    void step.offsetHeight;
    step.style.animation = '';
  }
}

/**
 * Open the registration screen. In self-service mode (default), fetches the
 * approved name list from the backend and renders it as a searchable,
 * scrollable list. In admin mode (S.adminRegistration === true), shows a
 * free-text name input for manual registration of any name.
 * @returns {Promise<void>}
 */
async function openRegister() {
  dismissSlotOverlay();
  selectedRegistrantName = null;
  clearInterval(registerCountdownTimer);
  clearAfterRegisterTimer();

  if (S.adminRegistration) {
    // Admin manual registration — show free-text input
    const input = document.getElementById('register-name-admin');
    input.value = '';
    document.getElementById('register-next-btn-admin').disabled = true;
    showRegisterStep('register-step-name-admin');
    navigate('register');
    setTimeout(() => input.focus(), 800);
  } else {
    // Self-service — fetch approved names and show searchable list
    document.getElementById('register-search').value = '';
    document.getElementById('register-next-btn').disabled = true;
    showRegisterStep('register-step-name');
    navigate('register');
    const names = await apiGetRegistrants();
    populateNameList(names);
    setTimeout(() => document.getElementById('register-search').focus(), 800);
  }
}

/**
 * Populate the registrant name list with selectable name items. Each name
 * becomes a button that the user can click to select it for registration.
 * Entrance stagger uses CSS --i / name-item-in (not transitionDelay), so
 * hover is not lagged after the list appears.
 * @param {string[]} names - Array of approved registrant names to display.
 */
function populateNameList(names) {
  const list = document.getElementById('register-name-list');
  const noResults = document.getElementById('register-no-results');
  list.innerHTML = '';

  if (names.length === 0) {
    list.style.display = 'none';
    noResults.style.display = '';
    noResults.textContent = formatContactAdminMessage('No names available.', 'for manual registration');
    return;
  }
  list.style.display = '';
  noResults.style.display = 'none';

  names.forEach((name, i) => {
    const btn = document.createElement('button');
    btn.className = 'name-item';
    btn.type = 'button';
    btn.dataset.name = name;
    btn.textContent = name;
    // Cap stagger at 0.6s (20 × 0.03s), matching the previous entrance cap
    btn.style.setProperty('--i', String(Math.min(i, 20)));
    btn.addEventListener('click', () => { selectRegistrantName(name, btn); });
    list.appendChild(btn);
  });
}

/**
 * Mark a registrant name as selected. Highlights the clicked item, deselects
 * any previously selected item, and enables the Continue button.
 * @param {string} name - The selected person's name.
 * @param {HTMLElement} btn - The clicked name-item button element.
 */
function selectRegistrantName(name, btn) {
  selectedRegistrantName = name;
  // Remove selection from all items and highlight the clicked one
  document.querySelectorAll('.name-item.selected').forEach(el => el.classList.remove('selected'));
  btn.classList.add('selected');
  // Enable the continue button now that a name is selected
  document.getElementById('register-next-btn').disabled = false;
}

/**
 * Submit the registration name and advance to the "tap your card" step. In
 * self-service mode, uses the selected name from the list and calls the
 * standard registration endpoint. In admin mode, reads the free-text input
 * and calls the admin registration endpoint. Starts a 60-second countdown.
 * On timeout or backend error, shows the error step and navigates back.
 * @returns {Promise<void>}
 */
async function submitRegistrationName() {
  let name;
  let endpoint;
  const btn = document.getElementById(
    S.adminRegistration ? 'register-next-btn-admin' : 'register-next-btn');
  if (btn.disabled) return; // a registration POST is already in flight

  if (S.adminRegistration) {
    // Admin manual registration — get name from text input
    name = document.getElementById('register-name-admin').value.trim();
    if (!name) return;
    endpoint = apiStartAdminRegistration;
  } else {
    // Self-service — get the name selected from the list
    name = selectedRegistrantName;
    if (!name) return;
    endpoint = apiStartRegistration;
  }

  // Disable the appropriate continue button to prevent double-submit
  btn.disabled = true;

  document.getElementById('register-confirm-name').textContent = name;
  showRegisterStep('register-step-tap');

  // Start 60-second countdown timer (must match REGISTRATION_TIMEOUT_SECONDS)
  let secs = 60;
  const cdEl = document.getElementById('register-countdown');
  cdEl.textContent = secs + 's';
  registerCountdownTimer = setInterval(() => {
    secs--;
    cdEl.textContent = secs + 's';
    if (secs <= 0) {
      clearInterval(registerCountdownTimer);
      showRegisterStep('register-step-error');
      document.getElementById('register-error-msg').textContent =
        'Registration timed out. Please try again.';
      scheduleAfterRegistration(3500);
    }
  }, 1000);

  // Tell backend to await the next NFC tap for registration
  const result = await endpoint(name);
  if (!result.success) {
    clearInterval(registerCountdownTimer);
    btn.disabled = false;
    showRegisterStep('register-step-error');
    document.getElementById('register-error-msg').textContent =
      withAdminNamesInText(result.detail || result.message || 'Could not start registration.');
    scheduleAfterRegistration(3500);
  }
}

/**
 * After registration succeeds or fails, return to idle so the next work-card
 * tap is a login. Do not restart an admin session — that leftover session
 * would treat the next tap as logout. If a work-card tap already started a
 * new session (SSE may still be in flight), leave that session alone.
 */
async function navigateAfterRegistration() {
  S.adminRegistration = false;
  apiCancelRegistration();
  if (S.screen !== 'register') return;

  if (!USE_DEMO) {
    try {
      const res = await fetch('/api/session');
      if (S.screen !== 'register') return;
      const data = await res.json();
      if (S.screen !== 'register') return;
      // overlay: leftover admin Register User session. A non-overlay
      // session is a work-card login (SSE may still be in flight).
      if (data.active && !data.overlay) return;
    } catch (_) { /* go idle */ }
  }

  if (S.screen !== 'register') return;
  await endSession();
}

/**
 * Cancel the in-progress registration flow, stop the countdown timer,
 * notify the backend, and return to the idle screen. If the cancel was
 * triggered during an admin-initiated registration, the admin session is
 * ended and the admin state is cleared so the system returns to a clean
 * idle state.
 */
function cancelRegistration() {
  clearInterval(registerCountdownTimer);
  clearAfterRegisterTimer();
  apiCancelRegistration();
  if (S.adminRegistration) {
    S.adminRegistration = false;
    adminSessionActive = false;
    endSession();
  } else {
    navigate('idle');
  }
}

/**
 * Handle a successful registration SSE event. Shows the success step with a
 * welcome message and automatically navigates back after 4 seconds.
 * @param {Object} data - The SSE event data containing the new user info.
 * @param {Object} data.user - The newly registered user object.
 * @param {string} data.user.name - The registered user's display name.
 */
function handleRegistrationSuccess(data) {
  clearInterval(registerCountdownTimer);
  if (S.screen !== 'register') return;
  showRegisterStep('register-step-success');
  document.getElementById('register-success-msg').textContent =
    `Welcome, ${data.user.name}! You can now tap your card to log in.`;
  scheduleAfterRegistration(4000);
}

/**
 * Handle a failed registration SSE event. Shows the error step with the failure
 * reason and automatically navigates back after 4 seconds.
 * @param {Object} data - The SSE event data containing the failure reason.
 * @param {string} [data.reason] - Human-readable failure reason string.
 */
function handleRegistrationFailed(data) {
  clearInterval(registerCountdownTimer);
  if (S.screen !== 'register') return;
  showRegisterStep('register-step-error');
  document.getElementById('register-error-msg').textContent =
    withAdminNamesInText(data.reason || 'Registration failed. Please try again.');
  scheduleAfterRegistration(4000);
}

/* ============================================================
   HIDDEN ADMIN PANEL — 5× tap on clock area within 8 seconds
============================================================ */
const adminTaps = [];
const ADMIN_TAP_COUNT = 5;
const ADMIN_TAP_WINDOW = 8000; // ms
let adminSessionActive = false;

/**
 * Record a tap on the clock area and check if the admin tap sequence (5 taps
 * within 8 seconds) has been completed. Opens the admin panel on success.
 */
function checkAdminTapSequence() {
  const now = Date.now();
  adminTaps.push(now);
  // Keep only taps within the time window
  while (adminTaps.length > 0 && (now - adminTaps[0]) > ADMIN_TAP_WINDOW) {
    adminTaps.shift();
  }
  if (adminTaps.length >= ADMIN_TAP_COUNT) {
    adminTaps.length = 0;
    toggleAdminPanel();
  }
}

/**
 * Toggle the admin panel overlay between open and closed states.
 */
function toggleAdminPanel() {
  const overlay = document.getElementById('overlay-admin');
  if (overlay.classList.contains('visible')) {
    dismissAdminToIdle();
  } else {
    openAdminPanel();
  }
}

/**
 * Open the admin panel overlay with a polygon-wipe entrance animation.
 */
async function openAdminPanel() {
  blurActiveInput();
  dismissSlotOverlay();
  const wasIdle = S.screen === 'idle';
  if (wasIdle) S.screen = 'admin';
  armIdle();
  const overlay = document.getElementById('overlay-admin');
  overlay.style.display = '';
  requestAnimationFrame(() => requestAnimationFrame(() => {
    overlay.classList.add('visible');
  }));
  // Establish the backend admin session up front so EVERY panel action (sync
  // status/preview/commit, export, software update) is authorized the moment
  // the panel opens — not only after the admin happens to use the Borrow/Return
  // shortcuts (which were previously the only callers of adminStartSession).
  await adminStartSession();
  refreshSyncStatus();
  reportKioskDisplay('admin');
}

/**
 * Close the admin panel overlay with a slide-left exit animation.
 * Does not end the session (Borrow/Return/Register keep it).
 */
function closeAdminPanel() {
  const overlay = document.getElementById('overlay-admin');
  if (!overlay || overlay.style.display === 'none') return;
  overlay.classList.add('hidden-left');
  setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-left');
    overlay.style.display = 'none';
    reportKioskDisplay(S.screen);
  }, 710);
}

/**
 * X / 5× toggle off: hide admin UI and end the overlay session so idle is idle.
 */
function dismissAdminToIdle() {
  closeAdminPanel();
  hideRegisterDeviceOverlay();
  apiCancelRegistration();
  adminSessionActive = false;
  endSession();
}

/**
 * Start a real backend admin session via POST /api/admin/session. The backend
 * finds the first active admin user in the database and creates a server-side
 * session so that subsequent API calls (borrow, return, sync) pass the
 * require_session check. Falls back to a demo-mode synthetic user when
 * USE_DEMO is true.
 * @returns {Promise<boolean>} True if the admin session was created, false on failure.
 */
async function adminStartSession(overlay = true) {
  if (USE_DEMO) {
    // Demo mode — no backend, use synthetic admin user
    adminSessionActive = true;
    S.user = { id: 0, name: 'Admin', role: 'admin' };
    fillMainMenu(S.user);
    return true;
  }

  try {
    const url = overlay ? '/api/admin/session' : '/api/admin/session?overlay=false';
    const res = await fetch(url, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) {
      // Backend rejected — show error and stay on current screen
      showToast(data.detail || 'Admin session failed', 'error');
      return false;
    }
    // 5-tap admin session — keep the backend admin user (the account that owns
    // this session's borrows/returns) so the badge can attribute them.
    adminSessionActive = true;
    S.user = data.user;
    fillMainMenu(S.user);
    return true;
  } catch (_) {
    showToast('Could not reach server', 'error');
    return false;
  }
}

/**
 * Admin shortcut: close the admin panel, start a real backend admin session,
 * navigate to the main menu, and then open the locker overlay. If the backend
 * session creation fails (e.g. no admin users enrolled), the panel closes but
 * navigation is aborted so the user stays on the current screen.
 * @returns {Promise<void>}
 */
async function adminGotoBorrow() {
  closeAdminPanel();
  const ok = await adminStartSession(false);
  if (!ok) return; // session creation failed — stay on current screen
  await sleep(300); // wait for panel close animation
  navigate('main-menu');
  await sleep(200); // wait for circle-reveal transition
  openBorrow();
  armIdle();
}

/**
 * Admin shortcut: close the admin panel, start a real backend admin session,
 * navigate to the main menu, and then open the return screen. If the backend
 * session creation fails (e.g. no admin users enrolled), the panel closes but
 * navigation is aborted so the user stays on the current screen.
 * @returns {Promise<void>}
 */
async function adminGotoReturn() {
  closeAdminPanel();
  const ok = await adminStartSession(false);
  if (!ok) return; // session creation failed — stay on current screen
  await sleep(300); // wait for panel close animation
  navigate('main-menu');
  await sleep(200); // wait for circle-reveal transition
  openReturn();
  armIdle();
}

/** @type {{timer:number, origDesc:string}|null} Pending sync confirmation, if any. */
let _syncPreview = null;

/**
 * Render the "Last sync: …" line in the admin footer from /api/admin/sync-status.
 * @returns {Promise<void>}
 */
async function refreshSyncStatus() {
  const el = document.getElementById('admin-sync-status');
  if (!el) return;
  try {
    const res = await fetch('/api/admin/sync-status');
    if (!res.ok) return;
    const s = await res.json();
    if (!s.at) { el.textContent = 'Last sync: never'; return; }
    const when = s.at_local
      ? `${s.at_local}${s.ago ? ' (' + s.ago + ')' : ''}`
      : new Date(s.at).toLocaleString();
    const verdict = s.ok ? `${s.imported} new, ${s.updated} updated` : `failed${s.message ? ': ' + s.message : ''}`;
    el.textContent = `Last sync: ${when} (${s.trigger}) — ${verdict}`;
  } catch (_) { /* status unavailable — leave the line as-is */ }
}

/**
 * Admin source sync with a preview-then-confirm flow. The first tap runs a
 * dry-run preview (/api/admin/sync-preview) and shows the add/update/skip diff
 * on the button; a second tap within the confirm window commits the import
 * (/api/admin/sync-source). Avoids native dialogs so it works in kiosk Chromium.
 * @returns {Promise<void>}
 */
async function adminSyncSource() {
  const btn = document.getElementById('admin-sync-source');
  const label = btn.querySelector('.admin-btn-label');
  const desc = btn.querySelector('.admin-btn-desc');

  const reset = (origDesc) => {
    label.textContent = 'Sync Source';
    if (origDesc !== undefined) desc.textContent = origDesc;
    btn.classList.remove('confirm');
    btn.style.pointerEvents = '';
  };

  // Second tap within the confirm window -> commit the import.
  if (_syncPreview) {
    const p = _syncPreview;
    _syncPreview = null;
    clearTimeout(p.timer);
    label.textContent = 'Syncing…';
    btn.style.pointerEvents = 'none';
    try {
      const res = await fetch('/api/admin/sync-source', { method: 'POST' });
      const data = await res.json();
      if (res.ok) showToast(`Synced: ${data.imported} new, ${data.updated} updated`, 'success');
      else showToast(data.detail || 'Sync failed', 'error');
    } catch (_) {
      showToast('Sync request failed', 'error');
    }
    reset(p.origDesc);
    refreshSyncStatus();
    return;
  }

  // First tap -> dry-run preview.
  const origDesc = desc.textContent;
  label.textContent = 'Checking…';
  btn.style.pointerEvents = 'none';
  try {
    const res = await fetch('/api/admin/sync-preview', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) {
      showToast(data.detail || 'Preview failed', 'error');
      reset();
      return;
    }
    const changes = data.imported + data.updated;
    if (changes === 0) {
      showToast(`Up to date — ${data.unchanged} unchanged, ${data.skipped} skipped`, 'success');
      reset();
      refreshSyncStatus();
      return;
    }
    label.textContent = `Apply ${changes} change${changes === 1 ? '' : 's'}?`;
    desc.textContent = `${data.imported} new · ${data.updated} upd · ${data.unchanged} same · ${data.skipped} skip — tap to apply`;
    btn.classList.add('confirm');
    btn.style.pointerEvents = '';
    const timer = setTimeout(() => { _syncPreview = null; reset(origDesc); }, 8000);
    _syncPreview = { timer, origDesc };
  } catch (_) {
    showToast('Preview request failed', 'error');
    reset();
  }
}

/**
 * Download the full database as an Excel workbook from the admin panel.
 * Fetches the binary .xlsx from the admin export endpoint, creates a
 * temporary blob URL, and triggers a browser download. Shows progress
 * feedback on the button and a toast on completion or failure.
 * @returns {Promise<void>}
 */
async function adminExportExcel() {
  const btn = document.getElementById('admin-export-excel');
  const label = btn.querySelector('.admin-btn-label');
  const origText = label.textContent;
  label.textContent = 'Downloading\u2026';
  btn.style.pointerEvents = 'none';

  try {
    const res = await fetch('/api/admin/export-excel');
    if (!res.ok) {
      const data = await res.json();
      showToast(data.detail || 'Export failed', 'error');
      return;
    }
    /* Convert the response body to a blob, create a temporary download
       link, click it to trigger the browser's save dialog, then clean up. */
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'smart_locker_data.xlsx';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast('Excel exported', 'success');
  } catch (_) {
    showToast('Export request failed', 'error');
  } finally {
    label.textContent = origText;
    btn.style.pointerEvents = '';
  }
}

/** @type {number} Bumped to cancel in-flight update / health polling. */
let updatePollGen = 0;

/** Terminal states when an update finished cleanly and the kiosk should reload. */
const UPDATE_SUCCESS_STATES = ['success', 'succeeded'];
/** Terminal states that never stop the service (refuse / nothing to apply). */
const UPDATE_DISMISS_STATES = ['up_to_date', 'idle', 'failed'];
/** Terminal states after a swap that failed and rolled back — show, don't reload. */
const UPDATE_ROLLBACK_STATES = ['rolled_back', 'rollback_unhealthy'];

/**
 * Parse the `at` timestamp from `/api/admin/update-status` (ISO-8601, often
 * with a colon-less timezone offset such as `+0200`).
 * @param {string|null|undefined} at - Timestamp from update-status.json.
 * @returns {number|null} Epoch milliseconds, or null if missing/unparseable.
 */
function parseUpdateAt(at) {
  if (!at || typeof at !== 'string') return null;
  const normalized = at.replace(/([+-]\d{2})(\d{2})$/, '$1:$2');
  const t = Date.parse(normalized);
  return Number.isFinite(t) ? t : null;
}

/**
 * Whether a status payload was written for this launch (not a leftover file).
 * @param {Object} data - JSON from `/api/admin/update-status`.
 * @param {number} launchedAt - `Date.now()` just before POST `/api/admin/update`.
 * @returns {boolean}
 */
function isFreshUpdateStatus(data, launchedAt) {
  const t = parseUpdateAt(data && data.at);
  if (t == null) return false;
  return t >= launchedAt - 15000; // 15s slack for systemd-run + truncated seconds
}

/**
 * Show the full-screen software-update overlay over the admin panel and
 * reset copy to the in-progress "Updating / Do not power off" state.
 */
function showUpdateOverlay() {
  updatePollGen += 1;
  S.updating = true;
  blurActiveInput();
  clearTimeout(S.idleTimer);
  clearInterval(S.cdTimer);
  const overlay = document.getElementById('overlay-update');
  const title = document.getElementById('update-title');
  const sub = document.getElementById('update-sub');
  const spinner = document.getElementById('update-spinner');
  const dismiss = document.getElementById('update-dismiss');
  if (title) title.textContent = 'Updating';
  if (sub) sub.classList.remove('hidden');
  if (spinner) spinner.classList.remove('hidden');
  if (dismiss) dismiss.classList.add('hidden');
  setUpdateStatusLine('Starting…', '');
  overlay.style.display = '';
  requestAnimationFrame(() => requestAnimationFrame(() => {
    overlay.classList.add('visible');
  }));
}

/**
 * Hide the software-update overlay with the same left wipe as inactivity.
 */
function hideUpdateOverlay() {
  const overlay = document.getElementById('overlay-update');
  if (!overlay.classList.contains('visible')) {
    overlay.style.display = 'none';
    return;
  }
  overlay.classList.add('hidden-left');
  setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-left');
    overlay.style.display = 'none';
  }, 710);
}

/**
 * Set the overlay status line and optional version caption.
 * @param {string} message - Text for the status line.
 * @param {string} [version] - Version string to show, or `''` to hide.
 */
function setUpdateStatusLine(message, version) {
  const statusEl = document.getElementById('update-status');
  if (statusEl && message != null) statusEl.textContent = message;
  if (arguments.length > 1) {
    const verEl = document.getElementById('update-version');
    if (!verEl) return;
    const text = version ? String(version) : '';
    verEl.textContent = text ? ('Version ' + text) : '';
    verEl.style.display = text ? '' : 'none';
  }
}

/**
 * Switch the overlay to a dismissible terminal result. Stops polling. The
 * overlay stays up until the user taps OK (no cancel of an in-flight update).
 * @param {string} message - Status line to show.
 * @param {{failed?: boolean, title?: string}} [opts] - Failure styling / title.
 */
function enterUpdateTerminal(message, opts) {
  opts = opts || {};
  updatePollGen += 1;
  S.updating = false;
  const spinner = document.getElementById('update-spinner');
  const sub = document.getElementById('update-sub');
  const dismiss = document.getElementById('update-dismiss');
  const title = document.getElementById('update-title');
  if (opts.title && title) title.textContent = opts.title;
  else if (opts.failed && title) title.textContent = 'Update failed';
  if (spinner) spinner.classList.add('hidden');
  if (sub) sub.classList.add('hidden');
  setUpdateStatusLine(message);
  if (dismiss) dismiss.classList.remove('hidden');
}

/**
 * Dismiss a terminal update result, clear `S.updating`, and restore the
 * admin panel (or idle underneath it). Does not reload.
 */
function dismissUpdateOverlay() {
  S.updating = false;
  updatePollGen += 1;
  hideUpdateOverlay();
}

/**
 * Trigger a software update from the admin panel. Confirms first, then shows
 * the full-screen overlay, then POSTs `/api/admin/update`. Demo mode never
 * POSTs — it shows a dismissible "Pi only" message after a brief overlay.
 * @returns {Promise<void>}
 */
async function adminUpdate() {
  if (S.updating) return;
  if (!confirm('Apply a software update now? Place smart_locker_update.zip on a USB stick or the locker shared folder first. The kiosk will show an update screen and restart briefly; a failed update rolls back automatically.')) {
    return;
  }

  showUpdateOverlay();

  if (USE_DEMO) {
    setUpdateStatusLine('Demo preview — on the Pi this screen stays until the update finishes.');
    const dismiss = document.getElementById('update-dismiss');
    if (dismiss) dismiss.classList.remove('hidden');
    return;
  }

  const launchedAt = Date.now();
  const gen = updatePollGen;
  try {
    const res = await fetch('/api/admin/update', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (gen !== updatePollGen) return;
    if (!res.ok) {
      const msg = data.detail || 'Update could not start';
      enterUpdateTerminal(msg, { failed: true, title: 'Update failed' });
      showToast(msg, 'error');
      return;
    }
    setUpdateStatusLine(data.message || 'Starting…');
    pollUpdateStatus(launchedAt, gen);
  } catch (_) {
    if (gen !== updatePollGen) return;
    const msg = 'Update request failed';
    enterUpdateTerminal(msg, { failed: true, title: 'Update failed' });
    showToast(msg, 'error');
  }
}

/**
 * Poll `/api/admin/update-status` while the API is up. Terminal-before-swap
 * (`up_to_date` / `idle` / `failed`) and rollback results stay on the overlay
 * with a dismiss button. `success` reloads. A failed fetch means the service
 * stopped for the swap — switch to `/api/health` polling.
 * @param {number} launchedAt - Epoch ms when the POST was sent.
 * @param {number} gen - `updatePollGen` snapshot; mismatch cancels this loop.
 * @returns {Promise<void>}
 */
async function pollUpdateStatus(launchedAt, gen) {
  while (S.updating && gen === updatePollGen) {
    await sleep(1500);
    if (!S.updating || gen !== updatePollGen) return;

    let data;
    try {
      const res = await fetch('/api/admin/update-status');
      if (!res.ok) {
        // 401/403 after a restart: session died with the process, not "still
        // swapping". Connection errors also land here. Both → health poll.
        setUpdateStatusLine('Installing…');
        await pollHealthAfterUpdate(gen);
        return;
      }
      data = await res.json();
    } catch (_) {
      setUpdateStatusLine('Installing…');
      await pollHealthAfterUpdate(gen);
      return;
    }

    const state = data.state || '';
    const message = data.message || state;
    const version = data.version || data.current_version || '';
    if (message) setUpdateStatusLine(message, version);

    const fresh = isFreshUpdateStatus(data, launchedAt);
    if (!fresh && (UPDATE_DISMISS_STATES.includes(state)
        || UPDATE_ROLLBACK_STATES.includes(state)
        || UPDATE_SUCCESS_STATES.includes(state))) {
      continue; // leftover status file from a previous run
    }

    if (UPDATE_SUCCESS_STATES.includes(state)) {
      setUpdateStatusLine('Restarting…', version);
      await sleep(400);
      if (gen !== updatePollGen) return;
      location.reload();
      return;
    }
    if (UPDATE_DISMISS_STATES.includes(state)) {
      enterUpdateTerminal(message, { failed: state === 'failed' });
      return;
    }
    if (UPDATE_ROLLBACK_STATES.includes(state)) {
      enterUpdateTerminal(message, { failed: true, title: 'Update failed' });
      return;
    }
  }
}

/**
 * Poll `/api/health` every ~2s after the update service has gone down.
 * Verdict comes from the public ``update`` field (no admin session). Reload
 * only on ``success``; rollback/failed stay on this overlay. Bound so a dead
 * API does not spin "Installing…" forever.
 * @param {number} gen - `updatePollGen` snapshot; mismatch cancels this loop.
 * @returns {Promise<void>}
 */
async function pollHealthAfterUpdate(gen) {
  const deadline = Date.now() + 180000;
  while (S.updating && gen === updatePollGen) {
    await sleep(2000);
    if (!S.updating || gen !== updatePollGen) return;
    if (Date.now() > deadline) {
      enterUpdateTerminal('Update is taking too long. Check logs/update.log on the Pi.', { failed: true });
      return;
    }
    try {
      const res = await fetch('/api/health');
      if (!res.ok) continue;
      const data = await res.json();
      const verdict = data && data.update;
      const state = (verdict && verdict.state) || '';
      const message = (verdict && verdict.message) || state;
      const version = (verdict && (verdict.version || verdict.current_version)) || '';

      if (UPDATE_ROLLBACK_STATES.includes(state) || state === 'failed') {
        enterUpdateTerminal(message, { failed: true, title: 'Update failed' });
        return;
      }
      if (UPDATE_SUCCESS_STATES.includes(state) && data.status === 'ok') {
        setUpdateStatusLine('Restarting…', version);
        await sleep(400);
        if (gen !== updatePollGen) return;
        location.reload();
        return;
      }
      // Health can be ok while status is still "updating" (written after the
      // health-gate). Keep waiting for success or rollback.
      if (data.status === 'ok') {
        setUpdateStatusLine(message || 'Installing…', version);
      }
    } catch (_) { /* service still down */ }
  }
}

/**
 * Admin shortcut: close the admin panel and open the registration screen in
 * admin mode (free-text name entry, bypasses registrant list validation).
 * The admin session stays active until the card is tapped so the backend
 * accepts POST /api/admin/register; after enroll the session is ended and
 * the kiosk returns to idle.
 * @returns {Promise<void>}
 */
async function adminRegisterUser() {
  closeAdminPanel();
  S.adminRegistration = true;
  await sleep(300); // wait for panel close animation
  openRegister();
}

/** @type {number|null} Bind-window countdown interval. */
let bindCountdownTimer = null;

/** @type {Array<Object>} Locker units on the admin manage list (tagged or not). */
let bindDevices = [];

/**
 * True when ``bindDevices`` came from a successful GET. A failed fetch must
 * not clear the cache (the list would lie empty and every slot would read
 * free), and the Add/change-slot steps must not paint a picker from it.
 * @type {boolean}
 */
let adminDevicesOk = false;

/** @type {Array<Object>} Catalog rows the Register Device add step offers. */
let registerableRows = [];
/** Last Register Device catalog-list load failure, or ''. */
let registerableError = '';
/** @type {string|null} PM of the catalog row picked on the add step. */
let selectedAddPm = null;
/** Debounce timer for the add-step search (filters registerableRows). */
let addSearchTimer = 0;

/**
 * Show a Register Device overlay step and hide the others.
 * @param {string} stepId - Element id of the step to show.
 */
function showBindStep(stepId) {
  document.querySelectorAll('#overlay-register-device .bind-step').forEach(el => {
    el.classList.toggle('hidden', el.id !== stepId);
  });
}

/**
 * Hide the Register Device overlay without ending the admin session.
 */
function hideRegisterDeviceOverlay() {
  clearInterval(bindCountdownTimer);
  const overlay = document.getElementById('overlay-register-device');
  if (!overlay || overlay.style.display === 'none') return;
  overlay.classList.add('hidden-left');
  setTimeout(() => {
    overlay.classList.remove('visible', 'hidden-left');
    overlay.style.display = 'none';
  }, 710);
}

/**
 * Close Register Device, cancel a pending bind, return toward admin/idle.
 */
function closeRegisterDevice() {
  clearInterval(bindCountdownTimer);
  apiCancelRegistration();
  hideRegisterDeviceOverlay();
  openAdminPanel();
}

/**
 * Open the admin Register Device overlay (add from Excel, or bind an existing row).
 * @returns {Promise<void>}
 */
async function adminRegisterDevice() {
  dismissSlotOverlay();
  closeAdminPanel();
  blurActiveInput();
  await sleep(300);
  const overlay = document.getElementById('overlay-register-device');
  overlay.style.display = '';
  showBindStep('bind-step-list');
  document.getElementById('bind-search').value = '';
  S.screen = 'admin';
  armIdle();
  requestAnimationFrame(() => requestAnimationFrame(() => {
    overlay.classList.add('visible');
  }));
  await populateBindList();
}

/** Debounce timer for Register Device bind-search (filters cached rows). */
let bindSearchTimer = 0;

/**
 * Fetch devices and render the bind list: name + PM (+ slot), unbound first.
 * Duplicate names stay as distinct rows (PM identifies the unit).
 * Search filters the cached list; pass refresh=true after a bind/register.
 * The manage list needs untagged rows too, so it reads the admin feed — not
 * the tagged-only kiosk list the borrow/return grids show.
 *
 * @param {boolean} [refresh=true] - When false, filter ``bindDevices`` without a GET.
 * @returns {Promise<void>}
 */
async function populateBindList(refresh) {
  const list = document.getElementById('bind-device-list');
  const note = document.getElementById('bind-list-note');
  if (!list) return;
  if (refresh !== false) {
    try {
      bindDevices = await apiGetAdminDevices();
      adminDevicesOk = true;
      if (note) note.textContent = '';
    } catch (_) {
      adminDevicesOk = false;
      if (note) {
        note.textContent = 'Device list unavailable — showing last known rows. ';
        const retry = document.createElement('button');
        retry.type = 'button';
        retry.className = 'bind-note-retry';
        retry.textContent = 'Retry';
        retry.addEventListener('click', () => { populateBindList(); });
        note.appendChild(retry);
      }
    }
  }
  const devices = bindDevices;
  const query = (document.getElementById('bind-search').value || '').toLowerCase().trim();
  const filtered = devices.filter(d => {
    if (!query) return true;
    const name = (d.name || '').toLowerCase();
    const pm = (d.pm_number || '').toLowerCase();
    return name.includes(query) || pm.includes(query);
  });
  filtered.sort((a, b) => {
    const at = a.has_tag ? 1 : 0;
    const bt = b.has_tag ? 1 : 0;
    if (at !== bt) return at - bt;
    const n = (a.name || '').localeCompare(b.name || '');
    if (n !== 0) return n;
    return (a.pm_number || '').localeCompare(b.pm_number || '');
  });
  list.innerHTML = '';
  filtered.forEach(dev => {
    const row = document.createElement('div');
    row.className = 'bind-row';
    const tagged = !!dev.has_tag;

    const info = document.createElement('div');
    info.className = 'bind-row-info';
    const nameEl = document.createElement('div');
    nameEl.className = 'bind-row-name';
    nameEl.textContent = dev.name || '';
    const metaEl = document.createElement('div');
    metaEl.className = 'bind-row-meta';
    const slot = dev.locker_slot != null ? ` · Slot ${dev.locker_slot}` : '';
    const ownerTxt = dev.borrower_name ? ` · ${dev.borrower_name}` : ' · Available';
    metaEl.textContent = `${dev.pm_number || '—'}${slot}${ownerTxt}`;
    info.appendChild(nameEl);
    info.appendChild(metaEl);

    const pill = document.createElement('span');
    pill.className = 'bind-tag-pill' + (tagged ? '' : ' unbound');
    pill.textContent = tagged ? 'Tagged' : 'No tag';

    const actions = document.createElement('div');
    actions.className = 'bind-row-actions';
    const bindBtn = document.createElement('button');
    bindBtn.type = 'button';
    bindBtn.className = 'bind-go';
    bindBtn.textContent = tagged ? 'Replace tag' : 'Bind';
    bindBtn.addEventListener('click', () => { startDeviceTagBind(dev); });
    actions.appendChild(bindBtn);
    const slotBtn = document.createElement('button');
    slotBtn.type = 'button';
    slotBtn.className = 'bind-unbind';
    slotBtn.textContent = 'Slot';
    slotBtn.addEventListener('click', () => { openChangeSlot(dev); });
    actions.appendChild(slotBtn);
    const ownerBtn = document.createElement('button');
    ownerBtn.type = 'button';
    ownerBtn.className = 'bind-unbind';
    ownerBtn.textContent = 'Owner';
    ownerBtn.addEventListener('click', () => { openChangeOwner(dev); });
    actions.appendChild(ownerBtn);
    if (tagged) {
      const unbindBtn = document.createElement('button');
      unbindBtn.type = 'button';
      unbindBtn.className = 'bind-unbind';
      unbindBtn.textContent = 'Unbind';
      unbindBtn.addEventListener('click', () => { unbindDeviceTag(dev); });
      actions.appendChild(unbindBtn);
    }
    const deleteBtn = document.createElement('button');
    deleteBtn.type = 'button';
    deleteBtn.className = 'bind-delete';
    deleteBtn.textContent = 'Delete';
    deleteBtn.addEventListener('click', () => { deleteRegisteredDevice(dev); });
    actions.appendChild(deleteBtn);

    row.appendChild(info);
    row.appendChild(pill);
    row.appendChild(actions);
    list.appendChild(row);
  });
}

/**
 * Start the 60s tap-the-sticker window for one locker device.
 * @param {Object} dev - Device row (id, name, pm_number).
 * @returns {Promise<void>}
 */
async function startDeviceTagBind(dev) {
  document.getElementById('bind-confirm-name').textContent =
    `${dev.name} (${dev.pm_number})`;
  showBindStep('bind-step-tap');
  let data = {};
  try {
    const res = await fetch(`/api/admin/devices/${dev.id}/bind-tag`, { method: 'POST' });
    data = await res.json().catch(() => ({}));
    if (!res.ok) {
      apiCancelRegistration();
      showBindStep('bind-step-error');
      document.getElementById('bind-error-msg').textContent =
        data.detail || 'Could not start bind.';
      setTimeout(() => {
        showBindStep('bind-step-list');
        populateBindList();
      }, 2500);
      return;
    }
  } catch (_) {
    apiCancelRegistration();
    showBindStep('bind-step-error');
    document.getElementById('bind-error-msg').textContent = 'Could not start bind.';
    setTimeout(() => {
      showBindStep('bind-step-list');
      populateBindList();
    }, 2500);
    return;
  }
  startBindCountdown(data.expires_in);
}

/** Minimum slot buttons shown in the picker (grows with occupied max + 1). */
const SLOT_GRID_MIN = 12;
/** Same cap as the Register Device / change-slot API (MAX_LOCKER_SLOT). */
const SLOT_GRID_MAX = 500;

/**
 * Effective minimum visible slot count in the picker.
 * @returns {number}
 */
function getMinVisibleSlots() {
  return S.defaultVisibleSlots || SLOT_GRID_MIN;
}

/**
 * Effective upper ceiling on locker slot numbers.
 * @returns {number}
 */
function getMaxLockerSlot() {
  return S.maxLockerSlot || SLOT_GRID_MAX;
}

/** @type {number|null} Slot chosen on the Add from Excel step. */
let selectedAddSlot = null;

/** @type {Object|null} Device being moved in the change-slot step. */
let slotChangeDevice = null;

/** @type {number|null} Slot chosen on the change-slot step. */
let selectedChangeSlot = null;

/** @type {Object|null} Device being re-owned in the change-owner step. */
let ownerChangeDevice = null;

/** @type {Array<string>} Owner name choices cached for the change-owner step. */
let bindOwnerNames = [];

/**
 * Device counts per locker slot, optionally ignoring one device (the one
 * being moved). Slots are shared labels — a count above zero is a hint,
 * not a block.
 * @param {number|null} [exceptId]
 * @returns {Map<number, number>} Slot number to device count.
 */
function occupiedSlots(exceptId) {
  const counts = new Map();
  bindDevices.forEach(d => {
    if (d.locker_slot == null) return;
    if (exceptId != null && d.id === exceptId) return;
    counts.set(d.locker_slot, (counts.get(d.locker_slot) || 0) + 1);
  });
  return counts;
}

/**
 * Find the lowest unoccupied locker slot number in ``1..getMaxLockerSlot()``.
 * Falls back to ``1`` if every slot up to the ceiling is occupied.
 * @param {Map<number, number>} occupied - Slot number to base device count.
 * @returns {number} Lowest free slot number (1-based).
 */
function firstFreeSlot(occupied) {
  const maxCeiling = getMaxLockerSlot();
  for (let n = 1; n <= maxCeiling; n++) {
    if (!occupied.has(n) || occupied.get(n) === 0) return n;
  }
  return 1;
}

/**
 * Build a human-readable hint describing which devices currently occupy ``slotNum``.
 * @param {number|null} slotNum - Selected locker slot number, or null if none.
 * @param {number|null} [exceptId] - Optional device ID to exclude (when moving a device).
 * @returns {string} Hint text for the slot picker toolbar.
 */
function slotOccupantsText(slotNum, exceptId) {
  if (slotNum == null) return 'Counts show devices after saving.';
  const occupants = bindDevices.filter(
    d => d.locker_slot === slotNum && (exceptId == null || d.id !== exceptId),
  );
  if (!occupants.length) {
    return `Slot ${slotNum} is free — counts show devices after saving.`;
  }
  const names = occupants.map(d => d.name || d.pm_number || `#${d.id}`);
  const shown = names.slice(0, 3).join(', ');
  const extra = names.length > 3 ? ` +${names.length - 3} more` : '';
  return `Slot ${slotNum} holds ${shown}${extra} — saving shares this slot.`;
}

/**
 * Reset a slot grid container so the next renderSlotGrid starts from a clean state.
 * @param {string} containerId - DOM ID of the slot grid container.
 */
function resetSlotGrid(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el.innerHTML = '';
  el._renderedCount = 0;
  el._currentCount = 0;
  el._slotBtns = [];
}

/**
 * Create a numbered slot tile button for the slot picker grid.
 * @param {number} n - Slot number (1-based).
 * @returns {HTMLButtonElement}
 */
function createSlotTileBtn(n) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'bind-slot-btn';
  btn.dataset.slot = String(n);
  btn.textContent = String(n);
  btn.addEventListener('click', () => {
    const pick = btn._onPick || (btn.parentElement && btn.parentElement._onPick);
    if (typeof pick === 'function') pick(n);
  });
  return btn;
}

/**
 * Update a numbered slot tile button's occupancy badge, title, and selection state in-place.
 * Only mutates DOM attributes/children when occupancy or selection state changed.
 * @param {HTMLButtonElement} btn - The slot button element.
 * @param {number} n - Slot number (1-based).
 * @param {Map<number, number>} occupied - Slot number to base device count.
 * @param {number|null} selected - Currently selected slot number.
 * @param {function(number): void} [onPick] - Latest selection callback.
 */
function updateSlotTileBtn(btn, n, occupied, selected, onPick) {
  if (onPick) {
    btn._onPick = onPick;
    if (btn.parentElement) btn.parentElement._onPick = onPick;
  }
  const occCount = (occupied.get(n) || 0) + (n === selected ? 1 : 0);
  const isSel = selected === n;

  if (btn._occCount !== occCount) {
    btn._occCount = occCount;
    let badge = btn.querySelector('.bind-slot-count');
    if (occCount > 0) {
      btn.classList.add('taken');
      btn.title = `${occCount} unit${occCount === 1 ? '' : 's'} in this slot`;
      const badgeText = `×${occCount}`;
      if (!badge) {
        badge = document.createElement('span');
        badge.className = 'bind-slot-count';
        badge.textContent = badgeText;
        btn.appendChild(badge);
      } else if (badge.textContent !== badgeText) {
        badge.textContent = badgeText;
      }
    } else {
      btn.classList.remove('taken');
      btn.removeAttribute('title');
      if (badge) badge.remove();
    }
  }

  if (btn._isSelected !== isSel) {
    btn._isSelected = isSel;
    btn.classList.toggle('selected', isSel);
  }
}

/**
 * Render a 1..N slot picker showing PREDICTED occupancy: base counts come
 * from ``occupied`` (all units for Add, all-but-the-edited-unit for change
 * slot) and the currently selected slot adds its in-flight +1 — so the
 * numbers preview the state after saving, nothing is written on selection.
 * Uses incremental DOM updates to preserve scroll position when selecting
 * or expanding slots via ``+ Add Slot`` / ``Slot #``.
 * @param {string} containerId
 * @param {Map<number, number>} occupied Slot number to base device count.
 * @param {number|null} selected
 * @param {function(number): void} onPick
 */
function renderSlotGrid(containerId, occupied, selected, onPick) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el._onPick = onPick;

  const minSlots = getMinVisibleSlots();
  const maxCeiling = getMaxLockerSlot();
  let maxUsed = 0;
  occupied.forEach((c, n) => { if (n > maxUsed) maxUsed = n; });
  const baseCount = Math.max(
    minSlots,
    maxUsed + 1,
    selected || 0,
    S.customSlotCount || 0,
    el._renderedCount || 0,
  );
  const count = Math.min(maxCeiling, baseCount);

  if (!el._renderedCount || count < el._renderedCount || !el.children.length) {
    el.innerHTML = '';
    el._renderedCount = 0;
    el._slotBtns = [];
  }

  for (let n = 1; n <= el._renderedCount; n++) {
    const btn = (el._slotBtns && el._slotBtns[n]) || el.querySelector(`[data-slot="${n}"]`);
    if (btn) updateSlotTileBtn(btn, n, occupied, selected, onPick);
  }

  let addBtn = el.querySelector('.bind-slot-add');
  if (count > el._renderedCount) {
    for (let n = el._renderedCount + 1; n <= count; n++) {
      const btn = createSlotTileBtn(n);
      updateSlotTileBtn(btn, n, occupied, selected, onPick);
      if (el._slotBtns) el._slotBtns[n] = btn;
      if (addBtn) {
        el.insertBefore(btn, addBtn);
      } else {
        el.appendChild(btn);
      }
    }
    el._renderedCount = count;
  }
  el._currentCount = count;

  if (count < maxCeiling) {
    if (!addBtn) {
      addBtn = document.createElement('button');
      addBtn.type = 'button';
      addBtn.className = 'bind-slot-btn bind-slot-add';
      addBtn.dataset.action = 'add-slot';
      addBtn.textContent = '+ Add Slot';
      addBtn.title = 'Add another locker slot to the grid';
      addBtn.addEventListener('click', () => {
        const ceiling = getMaxLockerSlot();
        const cur = el._currentCount || count;
        const nextSlot = Math.min(ceiling, cur + 1);
        S.customSlotCount = Math.max(S.customSlotCount || 0, nextSlot);
        if (typeof el._onPick === 'function') {
          el._onPick(nextSlot);
        }
        const target = el.querySelector(`[data-slot="${nextSlot}"]`);
        if (target) {
          target.scrollIntoView({
            block: 'nearest',
            behavior: PERF.lite ? 'auto' : 'smooth',
          });
        }
      });
      el.appendChild(addBtn);
    }
  } else if (addBtn) {
    addBtn.remove();
  }
}

/**
 * Jump directly to a custom slot number typed into a slot-jump input.
 * Validates against ``1..getMaxLockerSlot()``, expands ``S.customSlotCount``
 * if needed, selects the slot, re-renders the grid, and scrolls the tile into view.
 * @param {string} inputId - DOM ID of the slot jump text input.
 * @param {string} gridId - DOM ID of the slot grid container.
 * @param {string} errorId - DOM ID of the inline error paragraph.
 */
function jumpToLockerSlot(inputId, gridId, errorId) {
  const input = document.getElementById(inputId);
  const grid = document.getElementById(gridId);
  const errEl = document.getElementById(errorId);
  if (!input || !grid) return;
  if (!adminDevicesOk) {
    if (errEl) {
      errEl.textContent =
        'Device list unavailable — back out and retry the list before picking a slot.';
    }
    return;
  }
  const maxCeiling = getMaxLockerSlot();
  const trimmed = (input.value || '').trim();
  const n = /^\d+$/.test(trimmed) ? parseInt(trimmed, 10) : NaN;
  if (!Number.isInteger(n) || n < 1 || n > maxCeiling) {
    if (errEl) errEl.textContent = `Slot must be between 1 and ${maxCeiling}.`;
    return;
  }
  if (errEl) errEl.textContent = '';
  S.customSlotCount = Math.max(S.customSlotCount || 0, n);
  if (typeof grid._onPick === 'function') {
    grid._onPick(n);
  }
  blurActiveInput();
  const target = grid.querySelector(`[data-slot="${n}"]`);
  if (target) {
    target.scrollIntoView({
      block: 'nearest',
      behavior: PERF.lite ? 'auto' : 'smooth',
    });
  }
}

/**
 * Countdown on the tap-sticker step. Shared by Bind and Add from Excel.
 * @param {number} [ttlSeconds] - Optional TTL in seconds from the arm response.
 */
function startBindCountdown(ttlSeconds) {
  clearInterval(bindCountdownTimer);
  let secs = (typeof ttlSeconds === 'number' && ttlSeconds >= 1)
    ? Math.floor(ttlSeconds)
    : (S.pendingBindTtlSeconds || 60);
  const cdEl = document.getElementById('bind-countdown');
  cdEl.textContent = secs + 's';
  bindCountdownTimer = setInterval(() => {
    secs--;
    cdEl.textContent = secs + 's';
    if (secs <= 0) {
      clearInterval(bindCountdownTimer);
      apiCancelRegistration();
      showBindStep('bind-step-error');
      document.getElementById('bind-error-msg').textContent =
        'Bind timed out. Please try again.';
      setTimeout(() => {
        showBindStep('bind-step-list');
        populateBindList();
      }, 2500);
    }
  }, 1000);
}

/**
 * Fetch the catalog rows eligible for Register Device (Excel rows whose
 * equipment id is not a locker device yet) into ``registerableRows``, then
 * render the picker. The add-step field filters this list — the id a unit
 * registers under always comes from a picked row, never free text.
 * @returns {Promise<void>}
 */
async function loadRegisterableList() {
  registerableError = '';
  try {
    const res = await fetch('/api/admin/devices/registerable');
    if (res.ok) {
      registerableRows = await res.json();
    } else {
      const body = await res.json().catch(() => ({}));
      registerableRows = [];
      registerableError = typeof body.detail === 'string'
        ? body.detail : 'Could not load catalog units.';
    }
  } catch (_) {
    registerableRows = [];
    registerableError = 'Could not load catalog units. Check the connection.';
  }
  renderRegisterableList();
}

/**
 * Render the registerable rows filtered by the add-step search input.
 * Tapping a row selects it; a selection that falls outside the filter is
 * cleared so Continue can only pick a visible row.
 */
function renderRegisterableList() {
  const list = document.getElementById('bind-registerable-list');
  if (!list) return;
  const search = document.getElementById('bind-add-search');
  const query = (search && search.value || '').toLowerCase().trim();
  const rows = registerableRows.filter(r => {
    if (!query) return true;
    return (r.name || '').toLowerCase().includes(query)
        || (r.pm_number || '').toLowerCase().includes(query);
  });
  if (selectedAddPm && !rows.some(r => r.pm_number === selectedAddPm)) {
    selectedAddPm = null;
  }
  list.innerHTML = '';
  if (registerableError) {
    const failure = document.createElement('p');
    failure.className = 'bind-hint';
    failure.textContent = `${registerableError} `;
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'bind-note-retry';
    retry.textContent = 'Retry';
    retry.addEventListener('click', loadRegisterableList);
    failure.appendChild(retry);
    list.appendChild(failure);
    return;
  }
  if (!rows.length) {
    const empty = document.createElement('p');
    empty.className = 'bind-hint';
    empty.textContent = registerableRows.length
      ? 'No units match the search.'
      : 'No catalog units are waiting to be registered.';
    list.appendChild(empty);
    return;
  }
  rows.forEach(row => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'bind-registerable'
      + (row.pm_number === selectedAddPm ? ' selected' : '');
    btn.textContent = `${row.name} (${row.pm_number})`;
    btn.addEventListener('click', () => {
          selectedAddPm = row.pm_number === selectedAddPm ? null : row.pm_number;
      document.getElementById('bind-add-error').textContent = '';
      renderRegisterableList();
    });
    list.appendChild(btn);
  });
}

/**
 * Open the add step (pick a registerable unit + slot).
 * The slot picker is not painted when the manage list failed to load —
 * occupancy would be unknown and every slot would read free.
 */
function openAddFromExcel() {
  if (USE_DEMO) {
    showToast('Add device is Pi only', 'error');
    return;
  }
  document.getElementById('bind-add-search').value = '';
  document.getElementById('bind-add-error').textContent = '';
  const jumpInput = document.getElementById('bind-add-slot-jump');
  if (jumpInput) jumpInput.value = '';
  resetSlotGrid('bind-slot-grid');
  selectedAddSlot = adminDevicesOk ? firstFreeSlot(occupiedSlots()) : null;
  selectedAddPm = null;
  loadRegisterableList();
  const hintEl = document.getElementById('bind-add-slot-hint');
  const paint = () => {
    if (!adminDevicesOk) {
      // Slot occupancy is unknown — a picker painted now would show no counts.
      if (hintEl) hintEl.textContent = 'Counts show devices after saving.';
      document.getElementById('bind-add-error').textContent =
        'Device list unavailable — back out and retry the list before picking a slot.';
      return;
    }
    renderSlotGrid('bind-slot-grid', occupiedSlots(), selectedAddSlot, n => {
      selectedAddSlot = n;
      document.getElementById('bind-add-error').textContent = '';
      paint();
    });
    if (hintEl) hintEl.textContent = slotOccupantsText(selectedAddSlot);
  };
  paint();
  showBindStep('bind-step-add');
}

/**
 * POST PM + slot, then wait for the sticker tap (bind window already armed).
 * @returns {Promise<void>}
 */
async function submitRegisterDevice() {
  if (USE_DEMO) {
    showToast('Add from Excel is Pi only', 'error');
    return;
  }
  const pm = selectedAddPm;
  const err = document.getElementById('bind-add-error');
  err.textContent = '';
  if (!pm) {
    err.textContent = 'Pick a unit from the list.';
    return;
  }
  if (!selectedAddSlot) {
    err.textContent = 'Pick a slot.';
    return;
  }
  try {
    const res = await fetch('/api/admin/devices/register', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pm_number: pm, locker_slot: selectedAddSlot }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.detail;
      err.textContent = typeof detail === 'string' ? detail : 'Could not register.';
      return;
    }
    document.getElementById('bind-confirm-name').textContent =
      `${data.name} (${data.pm_number})`;
    showBindStep('bind-step-tap');
    startBindCountdown(data.expires_in);
  } catch (_) {
    err.textContent = 'Could not register.';
  }
}

/**
 * Open the change-slot step for an existing locker row.
 * @param {Object} dev
 */
function openChangeSlot(dev) {
  if (USE_DEMO && !adminDevicesOk) {
    bindDevices = DEMO_DEVICES;
    adminDevicesOk = true;
  }
  slotChangeDevice = dev;
  selectedChangeSlot = dev.locker_slot != null ? dev.locker_slot : null;
  document.getElementById('bind-slot-name').textContent =
    `${dev.name} (${dev.pm_number})`;
  document.getElementById('bind-slot-error').textContent = '';
  const jumpInput = document.getElementById('bind-change-slot-jump');
  if (jumpInput) jumpInput.value = '';
  resetSlotGrid('bind-change-slot-grid');
  const hintEl = document.getElementById('bind-change-slot-hint');
  const paint = () => {
    if (!adminDevicesOk) {
      // Slot occupancy is unknown — a picker painted now would show no counts.
      if (hintEl) hintEl.textContent = 'Counts show devices after saving.';
      document.getElementById('bind-slot-error').textContent =
        'Device list unavailable — back out and retry the list before picking a slot.';
      return;
    }
    renderSlotGrid(
      'bind-change-slot-grid',
      occupiedSlots(dev.id),
      selectedChangeSlot,
      n => {
        selectedChangeSlot = n;
        document.getElementById('bind-slot-error').textContent = '';
        paint();
      },
    );
    if (hintEl) hintEl.textContent = slotOccupantsText(selectedChangeSlot, dev.id);
  };
  paint();
  showBindStep('bind-step-slot');
}

/**
 * POST a new slot for the device opened in openChangeSlot.
 * @returns {Promise<void>}
 */
async function submitChangeSlot() {
  const err = document.getElementById('bind-slot-error');
  err.textContent = '';
  if (!slotChangeDevice) return;
  if (!selectedChangeSlot) {
    err.textContent = 'Pick a slot.';
    return;
  }
  if (USE_DEMO) {
    slotChangeDevice.locker_slot = selectedChangeSlot;
    showBindStep('bind-step-list');
    populateBindList();
    return;
  }
  try {
    const res = await fetch(`/api/admin/devices/${slotChangeDevice.id}/slot`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ locker_slot: selectedChangeSlot }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.detail;
      err.textContent = typeof detail === 'string' ? detail : 'Could not change slot.';
      return;
    }
    showBindStep('bind-step-list');
    await populateBindList();
  } catch (_) {
    err.textContent = 'Could not change slot.';
  }
}

/**
 * Open the change-owner step for an existing locker row. Prefills the
 * current borrower and loads the owner name choices; free text stays
 * possible for colleagues who have no card yet (cardless users).
 * @param {Object} dev - Device row (id, name, pm_number, borrower_name).
 */
function openChangeOwner(dev) {
  ownerChangeDevice = dev;
  document.getElementById('bind-owner-name').textContent =
    `${dev.name || 'Device'} (${dev.pm_number || '—'})`;
  const input = document.getElementById('bind-owner-input');
  if (input) input.value = dev.borrower_name || '';
  document.getElementById('bind-owner-error').textContent = '';
  bindOwnerNames = [];
  renderBindOwnerList();
  loadBindOwnerNames();
  showBindStep('bind-step-owner');
}

/**
 * Fetch owner name choices (registered users and registrants, excluding the
 * in-locker token) for the change-owner step. Failure keeps free-text entry usable.
 * @returns {Promise<void>}
 */
async function loadBindOwnerNames() {
  try {
    const res = await fetch('/api/dashboard/owners');
    if (!res.ok) return;
    const data = await res.json();
    const token = typeof data.in_locker_token === 'string'
      ? data.in_locker_token.trim().toLowerCase()
      : 'locker';
    const raw = Array.isArray(data.names) ? data.names : [];
    bindOwnerNames = raw.filter(n => {
      const low = String(n || '').trim().toLowerCase();
      return low && low !== 'locker' && low !== 'in locker' && low !== 'available' && low !== token;
    });
  } catch (_) {
    bindOwnerNames = [];
  }
  renderBindOwnerList();
}

/**
 * Render the owner name choices filtered by the step input. Tapping a name
 * fills the input and highlights the row; the filtered-out selection is
 * simply not shown again until the text changes.
 */
function renderBindOwnerList() {
  const list = document.getElementById('bind-owner-list');
  if (!list) return;
  const input = document.getElementById('bind-owner-input');
  const query = ((input && input.value) || '').toLowerCase().trim();
  const rows = bindOwnerNames.filter(n =>
    !query || String(n).toLowerCase().includes(query)
  );
  list.innerHTML = '';
  rows.forEach(name => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'bind-registerable'
      + (input && input.value.trim().toLowerCase() === String(name).toLowerCase()
        ? ' selected' : '');
    btn.textContent = name;
    btn.addEventListener('click', () => {
      if (input) input.value = name;
      document.getElementById('bind-owner-error').textContent = '';
      renderBindOwnerList();
    });
    list.appendChild(btn);
  });
}

/**
 * POST a new owner for the device opened in openChangeOwner. An empty owner
 * marks the unit Available back in the locker.
 * @param {string} ownerValue - New owner name, or '' for available.
 * @returns {Promise<void>}
 */
async function submitChangeOwner(ownerValue) {
  const err = document.getElementById('bind-owner-error');
  err.textContent = '';
  if (!ownerChangeDevice) return;
  const owner = (ownerValue || '').trim();
  if (USE_DEMO) {
    ownerChangeDevice.borrower_name = owner || null;
    showToast(owner ? `Assigned to ${owner}` : 'Marked available in locker', 'success');
    showBindStep('bind-step-list');
    populateBindList();
    return;
  }
  try {
    const res = await fetch(`/api/admin/devices/${ownerChangeDevice.id}/owner`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ owner }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const detail = data.detail;
      err.textContent = typeof detail === 'string' ? detail : 'Could not change owner.';
      return;
    }
    showToast(owner ? `Assigned to ${owner}` : 'Marked available in locker', 'success');
    showBindStep('bind-step-list');
    await populateBindList();
    if (S.user) await refreshAfterDeviceAction({});
  } catch (_) {
    err.textContent = 'Could not change owner.';
  }
}

/**
 * Clear tag_hmac on a device and refresh the bind list.
 * @param {Object} dev - Device row.
 * @returns {Promise<void>}
 */
async function unbindDeviceTag(dev) {
  try {
    const res = await fetch(`/api/admin/devices/${dev.id}/unbind-tag`, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      showToast(`Unbound ${dev.name} (${dev.pm_number})`, 'success');
      await populateBindList();
    } else {
      showToast(data.detail || 'Unbind failed', 'error');
    }
  } catch (_) {
    showToast('Unbind failed', 'error');
  }
}

/**
 * Permanently delete a registered device from the locker database after
 * confirmation, freeing its locker slot and NFC tag. Refreshes the bind list
 * and the kiosk grids so freed slots show immediately.
 * @param {Object} dev - Device row (id, name, pm_number, borrower_name).
 * @returns {Promise<void>}
 */
async function deleteRegisteredDevice(dev) {
  const loanNote = dev.borrower_name
    ? ` It is currently borrowed by ${dev.borrower_name}.`
    : '';
  if (!confirm(`Delete ${dev.name} (${dev.pm_number}) from the locker database?${loanNote} Its slot and NFC tag will be freed.`)) {
    return;
  }
  if (USE_DEMO) {
    bindDevices = bindDevices.filter(d => d.id !== dev.id);
    resetSlotGrid('bind-slot-grid');
    resetSlotGrid('bind-change-slot-grid');
    populateBindList(false);
    showToast(`Deleted ${dev.name} (${dev.pm_number})`, 'success');
    return;
  }
  try {
    const res = await fetch(`/api/admin/devices/${dev.id}/delete`, { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.detail || 'Delete failed', 'error');
      return;
    }
    resetSlotGrid('bind-slot-grid');
    resetSlotGrid('bind-change-slot-grid');
    showToast(`Deleted ${dev.name} (${dev.pm_number})`, 'success');
    await populateBindList();
    if (S.user) await refreshAfterDeviceAction({});
  } catch (_) {
    showToast('Delete failed', 'error');
  }
}

/**
 * Handle tag_bind_success SSE: show success, then return to the list.
 * @param {Object} data - SSE payload with device_name / pm_number.
 */
function handleTagBindSuccess(data) {
  const overlay = document.getElementById('overlay-register-device');
  if (!overlay || overlay.style.display === 'none') return;
  clearInterval(bindCountdownTimer);
  showBindStep('bind-step-success');
  const name = data.device_name || 'Device';
  const pm = data.pm_number ? ` (${data.pm_number})` : '';
  document.getElementById('bind-success-msg').textContent = `Bound ${name}${pm}.`;
  setTimeout(() => {
    showBindStep('bind-step-list');
    populateBindList();
  }, 2500);
}

/**
 * Handle tag_bind_failed SSE: show the reason, then return to the list.
 * @param {Object} data - SSE payload with reason.
 */
function handleTagBindFailed(data) {
  const overlay = document.getElementById('overlay-register-device');
  if (!overlay || overlay.style.display === 'none') return;
  clearInterval(bindCountdownTimer);
  showBindStep('bind-step-error');
  document.getElementById('bind-error-msg').textContent =
    data.reason || 'Bind failed. Please try again.';
  setTimeout(() => {
    showBindStep('bind-step-list');
    populateBindList();
  }, 2500);
}

/**
 * End the admin session from the admin panel. Closes the panel, clears the
 * admin session flag, and calls the standard session end flow.
 */
function adminEndSession() {
  closeAdminPanel();
  adminSessionActive = false;
  endSession();
}

/**
 * Stop the whole locker system: Chromium closes, then the smart-locker
 * service stops. The Pi stays powered on and comes back on the next boot.
 * Confirm first. Demo never POSTs.
 * @returns {Promise<void>}
 */
async function adminStopSystem() {
  if (S.updating) return;
  if (!confirm('Stop the locker system? The kiosk browser and the locker service will stop and stay stopped until the next boot. The Pi stays powered on.')) {
    return;
  }
  if (USE_DEMO) {
    showToast('Demo preview — Stop system is Pi only', 'success');
    return;
  }
  try {
    const res = await fetch('/api/admin/stop-system', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showToast(data.detail || 'Could not stop the system', 'error');
      return;
    }
    showToast(data.message || 'Stopping the locker system…', 'success');
  } catch (_) {
    showToast('Stop system request failed', 'error');
  }
}

/**
 * Show the full-screen shutting-down overlay over the admin panel.
 * Sets ``S.updating`` so SSE handlers ignore card taps until poweroff
 * finishes or the overlay is dismissed (failed start / demo).
 */
function showPowerOverlay() {
  S.updating = true;
  blurActiveInput();
  clearTimeout(S.idleTimer);
  clearInterval(S.cdTimer);
  const overlay = document.getElementById('overlay-power');
  if (!overlay) return;
  overlay.style.display = '';
  requestAnimationFrame(() => requestAnimationFrame(() => {
    overlay.classList.add('visible');
  }));
}

/**
 * Hide the shutting-down overlay (used when poweroff could not start).
 */
function hidePowerOverlay() {
  S.updating = false;
  const overlay = document.getElementById('overlay-power');
  if (!overlay) return;
  overlay.classList.remove('visible');
  overlay.style.display = 'none';
  const dismiss = document.getElementById('power-dismiss');
  if (dismiss) dismiss.classList.add('hidden');
}

/**
 * Power off the Pi. Confirm first. Demo never POSTs.
 * @returns {Promise<void>}
 */
async function adminShutdown() {
  if (S.updating) return;
  if (!confirm('Shut down the Raspberry Pi now? The locker will power off.')) {
    return;
  }
  showPowerOverlay();
  if (USE_DEMO) {
    showToast('Demo preview — Shut down is Pi only', 'success');
    const dismiss = document.getElementById('power-dismiss');
    if (dismiss) dismiss.classList.remove('hidden');
    return;
  }
  try {
    const res = await fetch('/api/admin/shutdown', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      hidePowerOverlay();
      showToast(data.detail || 'Could not shut down', 'error');
      return;
    }
  } catch (_) {
    hidePowerOverlay();
    showToast('Shut down request failed', 'error');
  }
}

/* ============================================================
   EVENT LISTENERS
============================================================ */
document.getElementById('btn-borrow').addEventListener('click', () => { openBorrow();  });
document.getElementById('btn-return').addEventListener('click', () => { openReturn();  });
document.getElementById('btn-end').addEventListener('click',    () => { endSession();  });

document.querySelectorAll('.back-btn').forEach(btn =>
  btn.addEventListener('click', () => { navigate(btn.dataset.target); })
);

document.getElementById('detail-close').addEventListener('click',  () => { closeDetail();      });
document.getElementById('confirm-btn').addEventListener('click',   () => { confirmAction();    });
document.getElementById('stay-btn').addEventListener('click',      () => { dismissInactivity(); });
document.getElementById('overlay-slot').addEventListener('click',  () => { dismissSlotOverlay(); });

// Registration — self-service (name list selection)
document.getElementById('idle-register-link').addEventListener('click', () => { openRegister(); });
document.getElementById('register-cancel-btn').addEventListener('click', () => { cancelRegistration(); });
document.getElementById('register-next-btn').addEventListener('click', () => { submitRegistrationName(); });

// Registration — search/filter: filter the name list as the user types
document.getElementById('register-search').addEventListener('input', (e) => {
  const query = e.target.value.toLowerCase().trim();
  const items = document.querySelectorAll('.name-item');
  let visibleCount = 0;
  items.forEach(item => {
    const match = item.dataset.name.toLowerCase().includes(query);
    item.style.display = match ? '' : 'none';
    if (match) visibleCount++;
  });
  // Show "no results" hint and hide the blank list box when all items are filtered out
  const list = document.getElementById('register-name-list');
  const noResults = document.getElementById('register-no-results');
  if (list) list.style.display = visibleCount === 0 ? 'none' : '';
  noResults.style.display = visibleCount === 0 ? '' : 'none';
  noResults.textContent = formatContactAdminMessage(
    items.length === 0 ? 'No names available.' : 'No matches found.',
    'for manual registration'
  );
  // Deselect if the selected name is now hidden
  if (selectedRegistrantName) {
    const selectedEl = document.querySelector('.name-item.selected');
    if (selectedEl && selectedEl.style.display === 'none') {
      selectedEl.classList.remove('selected');
      selectedRegistrantName = null;
      document.getElementById('register-next-btn').disabled = true;
    }
  }
});
// Enter/Done on the search field acts like the occluded Continue button —
// submits only when a list name is actually selected.
document.getElementById('register-search').addEventListener('keydown', e => {
  if (e.key === 'Enter' && !document.getElementById('register-next-btn').disabled) {
    submitRegistrationName();
  }
});

// Registration — admin manual (free-text input)
const regAdminInput = document.getElementById('register-name-admin');
regAdminInput.addEventListener('input', () => {
  document.getElementById('register-next-btn-admin').disabled = !regAdminInput.value.trim();
});
regAdminInput.addEventListener('keydown', e => {
  if (e.key === 'Enter' && regAdminInput.value.trim()) { submitRegistrationName(); }
});
document.getElementById('register-next-btn-admin').addEventListener('click', () => {
  submitRegistrationName();
});

// Admin panel — secret clock tap zone (5× tap within 8s)
document.querySelector('.clock').addEventListener('click', e => {
  e.stopPropagation();
  checkAdminTapSequence();
});

document.getElementById('admin-close').addEventListener('click', () => { dismissAdminToIdle(); });
document.getElementById('admin-goto-borrow').addEventListener('click', () => { adminGotoBorrow(); });
document.getElementById('admin-goto-return').addEventListener('click', () => { adminGotoReturn(); });
document.getElementById('admin-sync-source').addEventListener('click', () => { adminSyncSource(); });
document.getElementById('admin-register-user').addEventListener('click', () => { adminRegisterUser(); });
document.getElementById('admin-register-device').addEventListener('click', () => { adminRegisterDevice(); });
document.getElementById('bind-device-close').addEventListener('click', () => { closeRegisterDevice(); });
document.getElementById('bind-search').addEventListener('input', () => {
  clearTimeout(bindSearchTimer);
  bindSearchTimer = setTimeout(() => { populateBindList(false); }, 200);
});
document.getElementById('bind-add-search').addEventListener('input', () => {
  clearTimeout(addSearchTimer);
  addSearchTimer = setTimeout(renderRegisterableList, 200);
});
document.getElementById('bind-add-open').addEventListener('click', () => { openAddFromExcel(); });
document.getElementById('bind-add-back').addEventListener('click', () => { showBindStep('bind-step-list'); populateBindList(); });
document.getElementById('bind-add-submit').addEventListener('click', () => { submitRegisterDevice(); });
document.getElementById('bind-add-slot-jump-btn').addEventListener('click', () => {
  jumpToLockerSlot('bind-add-slot-jump', 'bind-slot-grid', 'bind-add-error');
});
document.getElementById('bind-add-slot-jump').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    jumpToLockerSlot('bind-add-slot-jump', 'bind-slot-grid', 'bind-add-error');
  }
});
document.getElementById('bind-slot-back').addEventListener('click', () => { showBindStep('bind-step-list'); });
document.getElementById('bind-slot-submit').addEventListener('click', () => { submitChangeSlot(); });
document.getElementById('bind-change-slot-jump-btn').addEventListener('click', () => {
  jumpToLockerSlot('bind-change-slot-jump', 'bind-change-slot-grid', 'bind-slot-error');
});
document.getElementById('bind-change-slot-jump').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    jumpToLockerSlot('bind-change-slot-jump', 'bind-change-slot-grid', 'bind-slot-error');
  }
});
document.getElementById('bind-owner-back').addEventListener('click', () => { showBindStep('bind-step-list'); });
document.getElementById('bind-owner-submit').addEventListener('click', () => {
  submitChangeOwner(document.getElementById('bind-owner-input').value.trim());
});
document.getElementById('bind-owner-available').addEventListener('click', () => { submitChangeOwner(''); });
document.getElementById('bind-owner-input').addEventListener('input', () => { renderBindOwnerList(); });
document.getElementById('bind-owner-input').addEventListener('keydown', e => {
  if (e.key === 'Enter') {
    submitChangeOwner(document.getElementById('bind-owner-input').value.trim());
  }
});
document.getElementById('admin-export-excel').addEventListener('click', () => { adminExportExcel(); });
document.getElementById('admin-update').addEventListener('click', () => { adminUpdate(); });
document.getElementById('admin-stop-system').addEventListener('click', () => { adminStopSystem(); });
document.getElementById('admin-shutdown').addEventListener('click', () => { adminShutdown(); });
document.getElementById('admin-end-session').addEventListener('click', () => { adminEndSession(); });
document.getElementById('update-dismiss').addEventListener('click', () => { dismissUpdateOverlay(); });
document.getElementById('power-dismiss').addEventListener('click', () => { hidePowerOverlay(); });

/* ============================================================
   INIT
============================================================ */
/**
 * Return a Promise that resolves after the specified delay. Utility for
 * simulating async delays in demo mode and sequencing UI transitions.
 * @param {number} ms - Delay in milliseconds.
 * @returns {Promise<void>} Resolves after the delay.
 */
function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

// Overlays start hidden so they don't briefly flash on page load
document.getElementById('overlay-inactivity').style.display    = 'none';
document.getElementById('overlay-device-detail').style.display = 'none';
document.getElementById('overlay-admin').style.display         = 'none';
document.getElementById('overlay-register-device').style.display = 'none';
document.getElementById('overlay-update').style.display        = 'none';
document.getElementById('overlay-power').style.display         = 'none';
document.getElementById('overlay-slot').style.display          = 'none';

// Enhancement E: split text on initial page load
initSplitText();

// Enhancement D: magnetic hover on action buttons — pointer-driven, so skip
// on the touch kiosk and in lite mode.
if (canHover && !PERF.lite) initMagneticHover();

// Seamless marquee: clone tracks to fill any viewport width. Kept in lite —
// the bar is a cheap translateX, and hiding it looked like a frozen ticker.
initMarquee();

/* ============================================================
   RUNTIME FPS PROBE — auto-downgrade to lite on a janky host
   Samples frame cadence in ~1.5s windows on the animated idle screen.
   Hardened against false downgrades (see MEM-20260614-1310): a WARM-UP
   delay skips the initial load/animation burst, and TWO CONSECUTIVE bad
   windows are required before switching to lite — so a single transient
   stall no longer strips the full UI. Skipped when already lite or when
   the user explicitly forced the full experience (?full).
   (On the Pi appliance the kiosk launches with ?lite, so this never runs
   there; it only guards mid-tier non-kiosk hosts.)
============================================================ */
function probePerformance() {
  if (PERF.lite || window.__FORCE_FULL__) return;

  const WINDOW_MS = 1500;       // length of one sample window
  const JANK_FRAME_MS = 22;     // a frame slower than this is ~below 45fps
  const JANK_SHARE = 0.35;      // window is "bad" if this share of frames are janky
  const WARMUP_MS = 1200;       // ignore the initial load/animation burst

  function sampleWindow(onDone) {
    let start = null, last = null, frames = 0, slow = 0;
    function tick(t) {
      if (PERF.lite) return;                     // already downgraded elsewhere
      if (start === null) { start = last = t; requestAnimationFrame(tick); return; }
      const dt = t - last; last = t; frames++;
      if (dt > JANK_FRAME_MS) slow++;
      if (t - start < WINDOW_MS) { requestAnimationFrame(tick); return; }
      onDone(frames >= 10 && slow / frames > JANK_SHARE);
    }
    requestAnimationFrame(tick);
  }

  // Warm up, then require two consecutive bad windows (hysteresis) to downgrade.
  setTimeout(() => sampleWindow((bad1) => {
    if (!bad1) return;                           // host holds up — stay full
    sampleWindow((bad2) => { if (bad2) enableLite(); });
  }), WARMUP_MS);
}
probePerformance();

/* ============================================================
   SSE — real-time events from backend (live mode only)
============================================================ */
/**
 * Establish a Server-Sent Events connection to the backend for real-time
 * push notifications. Handles auth success/failure, session end/timeout,
 * reader connect/disconnect, and registration success/failure events.
 * Automatically reconnects after 3 seconds on connection error.
 */
function connectSSE() {
  const source = new EventSource('/api/events');

  source.addEventListener('auth_success', e => {
    if (S.updating) return;
    clearAfterRegisterTimer();
    dismissSlotOverlay();
    const data = JSON.parse(e.data);
    adminSessionActive = false;
    S.user = data.user;
    fillMainMenu(data.user, data);
    navigate('main-menu');
    armIdle();
  });

  source.addEventListener('auth_failed', () => {
    if (S.updating) return;
    dismissSlotOverlay();
    showAuthFailed();
  });

  source.addEventListener('session_ended', () => {
    if (S.updating) return;
    endSession(false, true);
  });

  source.addEventListener('session_timeout', () => {
    if (S.updating) return;
    // After admin enroll the backend drops the overlay session immediately so
    // the next work-card tap is login. The NFC bridge then sees "session gone"
    // and would emit timeout; ignore it while the welcome/error step is up.
    if (S.screen === 'register') return;
    endSession(true, true);
  });

  source.addEventListener('reader_disconnected', () => {
    if (S.updating) return;
    showToast('NFC reader disconnected', 'error');
  });

  source.addEventListener('reader_connected', () => {
    if (S.updating) return;
    showToast('NFC reader reconnected', 'success');
  });

  source.addEventListener('registration_success', e => {
    if (S.updating) return;
    const data = JSON.parse(e.data);
    handleRegistrationSuccess(data);
  });

  source.addEventListener('registration_failed', e => {
    if (S.updating) return;
    const data = JSON.parse(e.data);
    handleRegistrationFailed(data);
  });

  source.addEventListener('device_action', e => {
    if (S.updating) return;
    const data = JSON.parse(e.data);
    keepSessionAliveFromTag();
    if (data.success && data.action === 'borrow') {
      showBorrowOverlay(data);
    } else if (data.success && data.action === 'return') {
      showSlotOverlay(data.device_name, data.locker_slot, { pm_number: data.pm_number });
    } else {
      dismissSlotOverlay();
      showToast(data.message || '', data.success ? 'success' : 'error');
    }
    if (S.user) refreshAfterDeviceAction(data);
  });

  source.addEventListener('device_tag_idle', e => {
    if (S.updating) return;
    const data = JSON.parse(e.data);
    keepSessionAliveFromTag();
    showToast(data.message || 'Tap your work card first.');
  });

  source.addEventListener('unknown_tag', e => {
    if (S.updating) return;
    const data = JSON.parse(e.data);
    keepSessionAliveFromTag();
    showToast(data.message || 'Unknown tag.');
  });

  source.addEventListener('tag_bind_success', e => {
    if (S.updating) return;
    handleTagBindSuccess(JSON.parse(e.data));
  });

  source.addEventListener('tag_bind_failed', e => {
    if (S.updating) return;
    handleTagBindFailed(JSON.parse(e.data));
  });

  source.addEventListener('device_updated', e => {
    if (S.updating) return;
    let data = {};
    try { data = JSON.parse(e.data || '{}'); } catch (_) {}
    if (data.deleted && S.selected && S.selected.id === data.device_id) {
      closeDetail();
    }
    // Owner/slot/delete edited from the dashboard or admin API — pull fresh rows so
    // an open grid and the Register Device manage list do not go stale.
    if (S.user) refreshAfterDeviceAction({});
    const overlay = document.getElementById('overlay-register-device');
    const listStep = document.getElementById('bind-step-list');
    if (overlay && overlay.style.display !== 'none'
        && listStep && !listStep.classList.contains('hidden')) {
      populateBindList();
    }
  });

  source.onerror = () => {
    source.close();
    setTimeout(connectSSE, 3000); // 3s delay before reconnecting after SSE error
  };
}

/**
 * Check if a user session is already active on the backend (handles browser refresh).
 * Restores the main menu only for a real work-card (or admin shortcut) session.
 * A leftover 5-tap overlay is not a login: stay on idle and do not POST overlay=false.
 * @returns {Promise<void>}
 */
async function checkExistingSession() {
  try {
    const res = await fetch('/api/session');
    const data = await res.json();
    // Leftover 5-tap overlay is not a work-card login. Do not open the
    // Locker menu or POST overlay=false (device tags would borrow/return
    // as that admin with no card).
    if (data.active && data.user && !data.overlay) {
      S.user = data.user;
      fillMainMenu(data.user);
      navigate('main-menu');
      armIdle();
      await fetch('/api/admin/session?overlay=false', { method: 'POST' }).catch(() => {});
    }
  } catch (_) { /* server not reachable — stay on idle */ }
}

if (USE_DEMO) {
  // In demo mode, clicking anywhere on the idle screen simulates a card tap
  document.getElementById('screen-idle').addEventListener('click', (e) => {
    // Don't intercept the register link
    if (e.target.closest('.idle-register-link')) return;
    handleTap();
  });
} else {
  loadSiteConfig();
  connectSSE();
  checkExistingSession();
  reportKioskDisplay('idle');
}

/* ============================================================
   DEV / SIMULATION — no-hardware tap injection
   Activates ONLY when the backend reports the fake NFC reader is
   running (SMART_LOCKER_FAKE_READER). In production /api/dev/status
   returns fake_reader:false, so nothing below is wired up and there
   is zero visible footprint. Provides six preset tap buttons (cards 1/2/3,
   tags A/S/D) plus the same keys; every one POSTs /api/dev/tap, which
   flows through the real NFC bridge exactly like a physical card tap
   (work-card login/logout, device-tag auto-intent, or pending bind).
============================================================ */
(function initDevTap() {
  fetch('/api/dev/status')
    .then(r => (r.ok ? r.json() : null))
    .then(status => {
      if (!status || !status.fake_reader) return;   // not in simulation mode

      /**
       * Fixed preset UIDs for the fake-reader tap panel. Cards live in the
       * 04… family, device tags in the 05… family so the two are visually
       * distinct. Every value is contiguous uppercase hex with an even digit
       * count, matching scripts/enroll_card.py `_normalize_uid` (which strips
       * whitespace, upper-cases, and rejects anything `bytes.fromhex` rejects),
       * so a seed script can enroll exactly these strings and later taps HMAC
       * to the same digest. (04…/05… also mirror the leading byte of real
       * 4-byte MIFARE UIDs without colliding with issued cards.)
       * @type {string[]} FAKE_CARD_UIDS — 3 work cards (panel keys 1/2/3).
       * @type {string[]} FAKE_TAG_UIDS — 3 device tags (panel keys A/S/D).
       */
      const FAKE_CARD_UIDS = ['040000A1', '040000A2', '040000A3'];
      const FAKE_TAG_UIDS = ['050000B1', '050000B2', '050000B3'];

      async function simulateTap(uid) {
        try {
          const res = await fetch('/api/dev/tap', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ uid }),
          });
          if (!res.ok) showToast('Simulated tap failed', 'error');
          // On success the auth_success / auth_failed SSE event drives the UI.
        } catch (_) {
          showToast('Simulated tap request failed', 'error');
        }
      }

      /**
       * Build one preset button that injects its UID via simulateTap.
       * @param {string} label - Visible keycap text (1/2/3 or A/S/D).
       * @param {string} uid - Fake UID to POST to /api/dev/tap.
       * @param {string} kind - 'card' (solid) or 'tag' (outline).
       * @returns {HTMLButtonElement}
       */
      function presetButton(label, uid, kind) {
        const b = document.createElement('button');
        b.type = 'button';
        b.textContent = label;
        b.title = (kind === 'card' ? 'Work card ' : 'Device tag ') + uid;
        b.setAttribute('aria-label', b.title + ' (developer tool)');
        Object.assign(b.style, {
          minWidth: '34px', padding: '6px 8px',
          font: '600 13px Inter, system-ui, sans-serif', color: '#fff',
          background: kind === 'card' ? '#009641' : 'transparent',
          border: '1px solid #009641', borderRadius: '6px',
          cursor: 'pointer',
        });
        b.addEventListener('click', () => simulateTap(uid));
        return b;
      }

      // Dev-only floating panel (kiosk palette, inline styles like the rest
      // of this block). Deliberately no entrance animation: the harness must
      // stay inert under prefers-reduced-motion and add no motion otherwise.
      const panel = document.createElement('div');
      panel.id = 'dev-tap-panel';
      Object.assign(panel.style, {
        position: 'fixed', right: '12px', bottom: '12px', zIndex: '9999',
        display: 'flex', flexDirection: 'column', gap: '6px',
        padding: '8px', background: '#181d24',
        border: '1px solid rgba(255,255,255,.25)', borderRadius: '8px',
        font: '600 12px Inter, system-ui, sans-serif', color: '#fff',
      });
      /**
       * Build one labeled preset row (Card 1/2/3 or Tag A/S/D).
       * @param {string} caption - Row label text.
       * @param {string[]} labels - Keycap texts.
       * @param {string[]} uids - Fake UIDs, one per keycap.
       * @param {string} kind - 'card' or 'tag'.
       * @returns {HTMLDivElement}
       */
      function presetRow(caption, labels, uids, kind) {
        const row = document.createElement('div');
        Object.assign(row.style, {
          display: 'flex', alignItems: 'center', gap: '6px',
        });
        const cap = document.createElement('span');
        cap.textContent = caption;
        Object.assign(cap.style, { minWidth: '36px', opacity: '.8' });
        row.appendChild(cap);
        labels.forEach((label, i) => row.appendChild(presetButton(label, uids[i], kind)));
        return row;
      }
      panel.appendChild(presetRow('Card', ['1', '2', '3'], FAKE_CARD_UIDS, 'card'));
      panel.appendChild(presetRow('Tag', ['A', 'S', 'D'], FAKE_TAG_UIDS, 'tag'));
      document.body.appendChild(panel);

      document.addEventListener('keydown', (e) => {
        if (e.repeat) return; // held key must not auto-repeat taps
        // This listener is only registered after fake_reader:true, so an
        // inactive harness has no handler at all. Preset keys additionally
        // stay out of editable focus and modified shortcuts (Ctrl+S etc.).
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        const target = e.target;
        const tag = target && target.tagName ? target.tagName.toUpperCase() : '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
        if (target && target.isContentEditable) return;
        const key = (e.key || '').toLowerCase();
        const cardIdx = '123'.indexOf(key);
        if (cardIdx !== -1) { simulateTap(FAKE_CARD_UIDS[cardIdx]); return; }
        const tagIdx = 'asd'.indexOf(key);
        if (tagIdx !== -1) { simulateTap(FAKE_TAG_UIDS[tagIdx]); }
      });

      console.info('[sim] Fake NFC reader active — tap panel keys 1/2/3 (cards) and A/S/D (tags).');
    })
    .catch(() => { /* dev status unavailable — ignore */ });
})();
