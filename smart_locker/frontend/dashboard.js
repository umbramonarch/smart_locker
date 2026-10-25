/**
 * @fileoverview Public dashboard: Inventory (Excel), Locker (SQLite), and
 *               Display (kiosk snapshot). Sort, search, status filter, and
 *               polling. Owner change is Inventory only (not locker PMs).
 *               Locker slots are editable from the Locker tab and the
 *               5-tap admin overlay. The 5-tap on the header clock opens
 *               users, logs, and NFC unbind / arm-bind. No login. No remote
 *               control of the kiosk.
 * @project smart_locker/frontend
 * @description Tabs switch locally. Inventory errors (share down) leave
 *              the Locker tab usable. Asset-label text and the max slot
 *              number come from /api/config.
 */

/* ── State ────────────────────────────────────────────────────────────────── */

/** Cached Inventory rows from the last successful Excel fetch. */
let inventoryData = [];
/** Cached Locker rows from SQLite. */
let devicesData = [];
/** True when Inventory last failed (share down / unreadable Excel). */
let inventoryError = '';

/** Current sort configuration per table. */
const sortState = {
  inventory: { key: null, dir: 'asc' },
  devices:   { key: null, dir: 'asc' },
};

/** Active status filter for the Locker table. */
let activeFilter = 'all';

/** Inventory search string (case-insensitive substring). */
let inventoryQuery = '';

/** How often to poll Inventory and Locker (milliseconds). */
const REFRESH_MS = 30_000;
/** How often to push the browser clock to the offline Pi (milliseconds). */
const TIME_SYNC_MS = 15 * 60 * 1000;
/** How often to poll the kiosk Display snapshot. */
const DISPLAY_MS = 2_000;
/** Debounce for Inventory search so each keystroke is not a full tbody rebuild. */
const SEARCH_DEBOUNCE_MS = 200;

/** In-flight ``fetchTables`` promise, or null. */
let tablesInFlight = null;
/** Inventory search debounce timer. */
let inventorySearchTimer = 0;
/** Last Inventory render fingerprint (skip identical tbody rebuilds). */
let lastInventoryStamp = '';
/** Last Locker render fingerprint. */
let lastDevicesStamp = '';

/** Names for the owner datalist (users + registrants + in-locker token). */
let ownerNames = [];
/** In-locker location token from /api/dashboard/owners (default 'Locker'). */
let ownerInLockerToken = 'Locker';
/** PM currently open in the owner dialog, or ''. */
let ownerEditPm = '';

/** Cached registered users for the 5-tap overlay. */
let usersData = [];
/** Cached transaction rows for the 5-tap overlay. */
let txData = [];
/** Transaction History search string (case-insensitive substring). */
let txQuery = '';

const adminTaps = [];
const ADMIN_TAP_COUNT = 5;
const ADMIN_TAP_WINDOW = 8000;


/**
 * Headers for dashboard POSTs — JSON body only; the dashboard is public.
 *
 * @returns {Object<string, string>} Fetch headers including Content-Type.
 */
function dashboardJsonHeaders() {
  return { 'Content-Type': 'application/json' };
}


/** User id currently open in the rename dialog, or null. */
let renameUserId = null;
/** True while a rename POST is in flight — Enter/click must not resend. */
let renameInFlight = false;

/** Highest locker slot number the site allows (GET /api/config). */
let maxLockerSlot = 500;
/** Device open in the slot dialog ({ id, pm, name, current }), or null. */
let slotEditTarget = null;
/** True while a slot POST is in flight — Enter/click must not resend. */
let slotInFlight = false;


/**
 * Apply the site join-key label to Inventory, Locker, and Transaction
 * History column headers.
 * @param {string} label - Display noun from GET /api/config.
 */
function applyAssetLabel(label) {
  const text = (label || '').trim();
  if (!text) return;
  ['col-asset-label', 'col-inventory-asset-label', 'col-tx-asset-label'].forEach(id => {
    const th = document.getElementById(id);
    if (th) th.textContent = text;
  });
}

/**
 * Load SMART_LOCKER_ASSET_LABEL from the public config endpoint.
 * @returns {Promise<void>}
 */
async function loadSiteConfig() {
  try {
    const res = await fetch('/api/config');
    if (!res.ok) return;
    const data = await res.json();
    if (data && typeof data.asset_label === 'string') applyAssetLabel(data.asset_label);
    if (data && typeof data.max_locker_slot === 'number' && data.max_locker_slot >= 1) {
      maxLockerSlot = data.max_locker_slot;
      const slotInput = document.getElementById('slot-input');
      if (slotInput) slotInput.max = String(maxLockerSlot);
    }
  } catch (_) { /* keep built-in column title */ }
}


/* ── Tabs ─────────────────────────────────────────────────────────────────── */

/**
 * Show one tab panel and mark its button selected.
 * @param {string} name - 'inventory' | 'locker' | 'display'.
 */
function showTab(name) {
  document.querySelectorAll('.tab-btn').forEach(btn => {
    const on = btn.dataset.tab === name;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.tab-panel').forEach(panel => {
    panel.hidden = panel.id !== `panel-${name}`;
  });
  if (name === 'display') fetchDisplay();
  else fetchTables();
}


/**
 * Currently selected public tab id.
 *
 * @returns {string} 'inventory' | 'locker' | 'display'.
 */
function activeTabName() {
  const on = document.querySelector('.tab-btn.active');
  return (on && on.dataset.tab) || 'inventory';
}


/* ── Data fetching ────────────────────────────────────────────────────────── */

/**
 * Fetch Locker (SQLite) and Inventory (Excel) independently so a down share
 * only fails Inventory. Skips overlapping polls and hidden-tab Excel copies.
 *
 * @returns {Promise<void>}
 */
async function fetchTables() {
  if (document.hidden) return;
  if (tablesInFlight) return tablesInFlight;
  tablesInFlight = _fetchTablesWork().finally(() => { tablesInFlight = null; });
  return tablesInFlight;
}


/**
 * Parallel Locker + optional Inventory GETs for the visible tab.
 *
 * @returns {Promise<void>}
 */
async function _fetchTablesWork() {
  const tab = activeTabName();
  const wantInventory = tab === 'inventory';
  const devicesP = fetch('/api/dashboard/devices')
    .then(async (res) => {
      if (res.ok) devicesData = await res.json();
    })
    .catch(() => { /* keep stale locker rows */ });
  const inventoryP = wantInventory
    ? fetch('/api/dashboard/inventory')
      .then(async (res) => {
        if (res.ok) {
          inventoryData = await res.json();
          inventoryError = '';
        } else {
          inventoryData = [];
          let detail = 'Catalog Excel is not available.';
          try {
            const body = await res.json();
            if (body && body.detail) detail = String(body.detail);
          } catch (_) { /* keep default */ }
          inventoryError = detail;
        }
      })
      .catch(() => {
        inventoryError = 'Catalog Excel is not available.';
      })
    : Promise.resolve();
  await Promise.all([devicesP, inventoryP]);
  renderDevices();
  if (wantInventory) renderInventory();
  updateTimestamp();
}


/**
 * Load dropdown names (registered users + registrants + in-locker token),
 * merged with active user names from the 5-tap overlay cache and (for
 * non-locker catalog rows only) distinct non-empty Inventory locations —
 * deduplicated case-insensitively.
 *
 * @param {boolean} [lockerDevice=false] - When true, omit free-form Inventory
 *   place names (e.g. "Repair") so they are not suggested as locker borrowers.
 */
async function fetchOwners(lockerDevice = false) {
  try {
    const res = await fetch('/api/dashboard/owners');
    if (!res.ok) return;
    const data = await res.json();
    if (typeof data.in_locker_token === 'string' && data.in_locker_token.trim()) {
      ownerInLockerToken = data.in_locker_token.trim();
    }
    const merged = [];
    const seen = new Set();
    const add = (n) => {
      const name = (n || '').trim();
      const key = name.toLowerCase();
      if (!name || seen.has(key)) return;
      seen.add(key);
      merged.push(name);
    };
    (Array.isArray(data.names) ? data.names : []).forEach(add);
    usersData.filter(u => u && u.is_active).forEach(u => add(u.display_name));
    if (!lockerDevice) {
      inventoryData.forEach(d => add(d && d.location));
    }
    ownerNames = merged;
    fillOwnerDatalist();
  } catch (_) { /* keep last names */ }
}


/**
 * Rebuild the owner <datalist> from cached names.
 */
function fillOwnerDatalist() {
  const list = document.getElementById('owner-names');
  if (!list) return;
  list.innerHTML = ownerNames.map(n => `<option value="${esc(n)}"></option>`).join('');
}


/**
 * Poll what the Riverdi is showing. View only — never POSTs to the kiosk.
 */
async function fetchDisplay() {
  if (document.hidden) return;
  if (activeTabName() !== 'display') return;
  try {
    const res = await fetch('/api/dashboard/display');
    if (!res.ok) return;
    const data = await res.json();
    const screenEl = document.getElementById('display-screen');
    const userEl = document.getElementById('display-user');
    if (screenEl) screenEl.textContent = data.label || data.screen || '—';
    if (userEl) userEl.textContent = data.occupied ? 'In use' : 'Idle';
  } catch (_) { /* keep last snapshot */ }
}


/**
 * Render a FastAPI error body as one short human-readable line.
 *
 * A handler-raised HTTPException sends `detail` as a string (403, 503), but a
 * request-validation failure sends it as a list of objects, so interpolating
 * `detail` directly would print `[object Object]`. Flatten either shape, and
 * ignore anything else.
 * @param {any} body - Parsed JSON response body (may be null/undefined).
 * @param {number} status - HTTP status, used as the last-resort label.
 * @returns {string} A message suitable for the console and the tooltip.
 */
function clockSyncErrorText(body, status) {
  const detail = body && body.detail;
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === 'string') return item;
        const msg = item && item.msg;
        if (typeof msg !== 'string' || !msg) return '';
        const loc = Array.isArray(item.loc) ? item.loc.filter((p) => p !== 'body').join('.') : '';
        return loc ? loc + ': ' + msg : msg;
      })
      .filter(Boolean);
    if (parts.length) return parts.join('; ');
  }
  return 'HTTP ' + status;
}


/**
 * Synchronize the offline Raspberry Pi appliance clock with the browser's
 * current epoch timestamp. If the server reports that a clock drift (> 5s)
 * was corrected (`synced: true`), immediately re-fetch the dashboard tables
 * so calibration badges and countdowns reflect the updated date. A refused
 * sync (403 when the target predates recorded history, 503 when the
 * transaction log is unreadable) leaves the appliance clock untouched, so it
 * is surfaced instead of dropped: an operator looking at a stale date needs
 * to know why it stopped moving.
 */
async function syncServerClock() {
  const stampEl = document.getElementById('last-updated');
  try {
    const res = await fetch('/api/system/time-sync', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify({ epoch_ms: Date.now(), iso: new Date().toISOString() }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => null);
      const reason = clockSyncErrorText(err, res.status);
      console.warn('Clock sync refused:', reason);
      if (stampEl) stampEl.title = 'Clock sync refused — ' + reason;
      return;
    }
    if (stampEl) stampEl.title = '';
    const data = await res.json().catch(() => ({}));
    if (data && data.synced) {
      lastInventoryStamp = '';
      lastDevicesStamp = '';
      if (tablesInFlight) {
        try { await tablesInFlight; } catch (_) { /* ignore */ }
      }
      await fetchTables();
      const overlay = document.getElementById('admin-overlay');
      if (overlay && !overlay.hidden) {
        await fetchAdminTables();
      }
    }
  } catch (_) { /* network or offline error — ignore */ }
}


/**
 * Update the "Last updated" label in the header with the current time.
 */
function updateTimestamp() {
  const el = document.getElementById('last-updated');
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  const ss = String(now.getSeconds()).padStart(2, '0');
  el.textContent = `Updated ${hh}:${mm}:${ss}`;
}


/* ── Sorting ──────────────────────────────────────────────────────────────── */

/**
 * Sort an array of objects by a given key in the specified direction.
 *
 * @param {Object[]} data  - Array of row objects to sort.
 * @param {string}   key   - Object property name to sort by.
 * @param {string}   dir   - 'asc' or 'desc'.
 * @returns {Object[]} Sorted copy of the input array.
 */
function sortData(data, key, dir) {
  return [...data].sort((a, b) => {
    let va = a[key];
    let vb = b[key];

    if (va == null || va === '') return 1;
    if (vb == null || vb === '') return -1;

    if (typeof va === 'number' && typeof vb === 'number') {
      return dir === 'asc' ? va - vb : vb - va;
    }

    va = String(va).toLowerCase();
    vb = String(vb).toLowerCase();
    const cmp = va.localeCompare(vb);
    return dir === 'asc' ? cmp : -cmp;
  });
}


/**
 * Handle a click on a sortable column header.
 *
 * @param {string} table - Table identifier ('inventory' or 'devices').
 * @param {string} key   - Column key that was clicked.
 */
function handleSort(table, key) {
  const state = sortState[table];
  if (state.key === key) {
    state.dir = state.dir === 'asc' ? 'desc' : 'asc';
  } else {
    state.key = key;
    state.dir = 'asc';
  }

  const tableEl = document.getElementById(`${table}-table`);
  tableEl.querySelectorAll('th').forEach(th => {
    th.classList.remove('sort-asc', 'sort-desc');
    if (th.dataset.sort === key) {
      th.classList.add(state.dir === 'asc' ? 'sort-asc' : 'sort-desc');
    }
  });

  if (table === 'inventory') renderInventory();
  else renderDevices();
}


/* ── Rendering ────────────────────────────────────────────────────────────── */

/**
 * Render Inventory from cached Excel rows, applying search and sort.
 */
function renderInventory() {
  const errorEl = document.getElementById('inventory-error');
  const tbody = document.getElementById('inventory-tbody');
  const empty = document.getElementById('inventory-empty');
  const count = document.getElementById('inventory-count');

  if (inventoryError) {
    errorEl.textContent = inventoryError;
    errorEl.style.display = '';
    tbody.innerHTML = '';
    empty.style.display = 'none';
    count.textContent = '';
    lastInventoryStamp = '';
    return;
  }
  errorEl.style.display = 'none';

  let data = inventoryData;
  const q = inventoryQuery.trim().toLowerCase();
  if (q) {
    data = data.filter(d =>
      Object.values(d).some(v => v != null && String(v).toLowerCase().includes(q))
    );
  }

  const s = sortState.inventory;
  if (s.key) data = sortData(data, s.key, s.dir);

  count.textContent = `${data.length} / ${inventoryData.length}`;

  const stamp = `${inventoryError}|${q}|${s.key}|${s.dir}|${data.length}|${JSON.stringify(data)}`;
  if (stamp === lastInventoryStamp) return;
  lastInventoryStamp = stamp;

  if (data.length === 0) {
    tbody.innerHTML = '';
    empty.style.display = '';
    return;
  }
  empty.style.display = 'none';

  tbody.innerHTML = data.map(d => `
    <tr>
      <td>${esc(d.pm_number)}</td>
      <td>${esc(d.name)}</td>
      <td>${esc(d.manufacturer)}</td>
      <td>${esc(d.model)}</td>
      <td>${esc(d.serial_number)}</td>
      <td>${ownerCell(d.pm_number, d.location, d.in_locker)}</td>
      <td>${calCell(d)}</td>
    </tr>
  `).join('');
}


/**
 * Render the Locker table from cached SQLite data.
 */
function renderDevices() {
  let data = devicesData;

  if (activeFilter !== 'all') {
    data = data.filter(d => d.status === activeFilter);
  }

  const s = sortState.devices;
  if (s.key) data = sortData(data, s.key, s.dir);

  const tbody = document.getElementById('devices-tbody');
  const empty = document.getElementById('devices-empty');
  const count = document.getElementById('device-count');

  const avail = devicesData.filter(d => d.status === 'available').length;
  count.textContent = `${avail} available / ${devicesData.length} total`;

  const stamp = `${activeFilter}|${s.key}|${s.dir}|${data.length}|${JSON.stringify(data)}`;
  if (stamp === lastDevicesStamp) return;
  lastDevicesStamp = stamp;

  if (data.length === 0) {
    tbody.innerHTML = '';
    empty.style.display = '';
    return;
  }
  empty.style.display = 'none';

  tbody.innerHTML = data.map(d => `
    <tr>
      <td>${esc(d.locker_slot ?? '—')}</td>
      <td>${esc(d.pm_number)}</td>
      <td>${esc(d.name)}</td>
      <td>${esc(d.device_type ?? '')}</td>
      <td><span class="status-badge ${d.status}">${d.status}</span></td>
      <td>${ownerCell(d.pm_number, d.borrower_name ?? '', true)}</td>
      <td>${d.has_tag ? 'Tagged' : 'No tag'}</td>
      <td>${calCell(d)}</td>
    </tr>
  `).join('');
}


/**
 * Calibration cell: the ISO date, wrapped in a badge while the state is
 * due_soon/due/overdue ('ok' and dateless rows stay plain).
 *
 * @param {Object} d - Inventory or Locker row (calibration_* fields).
 * @returns {string} HTML for the cell.
 */
function calCell(d) {
  const state = d.calibration_state;
  const date = esc(d.calibration_due ?? '');
  if (!date || !state || state === 'ok') return date;
  return `<span class="cal-badge ${esc(state)}">${date}</span>`;
}


/* ── Utility ──────────────────────────────────────────────────────────────── */

/**
 * Escape a string for safe HTML insertion (prevents XSS).
 *
 * @param {string} str - Raw string to escape.
 * @returns {string} HTML-safe string with &, <, >, ", ' escaped.
 */
function esc(str) {
  if (str == null) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}


/**
 * Owner / location cell for Inventory and Locker.
 * Locker-registered devices render plain read-only text on the main tabs
 * (borrower and slot edits for locker devices are restricted to the 5-tap
 * Admin overlay and Kiosk Admin); non-locker catalog rows on Inventory
 * render a clickable button to update Excel Location.
 *
 * @param {string} pm - Equipment number.
 * @param {string} owner - Current owner text (may be empty).
 * @param {boolean} [inLocker=false] - True for locker-registered devices.
 * @returns {string} Cell HTML.
 */
function ownerCell(pm, owner, inLocker = false) {
  const text = owner || '—';
  if (inLocker) return esc(text);
  return `<button type="button" class="owner-btn" data-pm="${esc(pm)}" data-owner="${esc(owner || '')}" data-in-locker="0">${esc(text)}</button>`;
}


/**
 * Clickable locker-slot cell for the Locker tab and the admin overlay.
 * Opens the slot dialog for the device.
 *
 * @param {Object} d - Locker row (id, pm_number, name, locker_slot).
 * @returns {string} Button HTML.
 */
function slotCell(d) {
  const text = d.locker_slot != null ? String(d.locker_slot) : '—';
  const idAttr = d.id != null ? String(d.id) : '';
  const slotAttr = d.locker_slot != null ? String(d.locker_slot) : '';
  return `<button type="button" class="slot-btn" data-slot-id="${esc(idAttr)}" data-slot-pm="${esc(d.pm_number)}" data-slot-name="${esc(d.name)}" data-slot-current="${esc(slotAttr)}" title="Change locker slot">${esc(text)}</button>`;
}


/**
 * Open the owner dialog for one PM.
 *
 * @param {string} pm - Equipment number.
 * @param {string} current - Current owner text to prefill.
 * @param {boolean} [isLocker=false] - True when the PM is a locker device;
 *   the SQLite borrower is edited and a one-click return-to-locker shows.
 */
function openOwnerDialog(pm, current, isLocker = false) {
  ownerEditPm = pm;
  const lockerDevice = isLocker || devicesData.some(d => d && d.pm_number === pm);
  const dialog = document.getElementById('owner-dialog');
  const pmEl = document.getElementById('owner-dialog-pm');
  const input = document.getElementById('owner-input');
  const err = document.getElementById('owner-dialog-error');
  const returnBtn = document.getElementById('owner-return-locker');
  if (pmEl) pmEl.textContent = pm;
  if (returnBtn) returnBtn.hidden = !lockerDevice;
  if (input) {
    // An in-locker token (e.g. 'Locker') is a place, not a borrower — start
    // blank so a new name can be typed without clearing the field first.
    input.value = lockerDevice && current === ownerInLockerToken ? '' : (current || '');
    input.placeholder = lockerDevice ? 'Enter borrower name or leave blank for Locker' : '';
  }
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  fetchOwners(lockerDevice);
  if (dialog) dialog.hidden = false;
  if (input) input.focus();
}


/**
 * Hide the owner dialog without writing.
 */
function closeOwnerDialog() {
  ownerEditPm = '';
  const dialog = document.getElementById('owner-dialog');
  if (dialog) dialog.hidden = true;
}


/**
 * Confirm the owner change and POST it.
 */
async function confirmOwnerEdit() {
  const pm = ownerEditPm;
  const input = document.getElementById('owner-input');
  const err = document.getElementById('owner-dialog-error');
  const btn = document.getElementById('owner-confirm');
  if (!pm || !input) return;
  const owner = input.value.trim();
  if (btn) btn.disabled = true;
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  try {
    const res = await fetch('/api/dashboard/owner', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify({ pm_number: pm, owner }),
    });
    if (!res.ok) {
      let detail = 'Could not change owner.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (err) {
        err.textContent = detail;
        err.style.display = '';
      }
      return;
    }
    closeOwnerDialog();
    const overlay = document.getElementById('admin-overlay');
    const overlayOpen = !!(overlay && !overlay.hidden);
    if (overlayOpen) {
      const status = document.getElementById('admin-tag-status');
      if (status) status.textContent = owner ? `Owner of ${pm} set to ${owner}.` : `${pm} returned to locker.`;
    }
    await Promise.all([
      fetchTables(),
      overlayOpen ? fetchAdminTables() : Promise.resolve(),
    ]);
  } catch (_) {
    if (err) {
      err.textContent = 'Could not change owner.';
      err.style.display = '';
    }
  } finally {
    if (btn) btn.disabled = false;
  }
}


/* ── Slot edit ───────────────────────────────────────────────────────────── */

/**
 * Lowest locker slot (>= 1) not used by any other device row.
 *
 * @param {string} excludePm - PM being moved; its own slot stays available.
 * @returns {number|null} First free slot number in 1..maxLockerSlot, or null when full.
 */
function firstFreeDashboardSlot(excludePm) {
  const used = new Set();
  devicesData.forEach(d => {
    if (!d || d.pm_number === excludePm) return;
    const slot = Number(d.locker_slot);
    if (Number.isInteger(slot) && slot >= 1) used.add(slot);
  });
  let slot = 1;
  while (slot <= maxLockerSlot && used.has(slot)) slot += 1;
  return slot <= maxLockerSlot ? slot : null;
}


/**
 * Say whether the typed slot is free or already holds another device.
 */
function updateSlotDialogHint() {
  const input = document.getElementById('slot-input');
  const hint = document.getElementById('slot-dialog-hint');
  if (!input || !hint || !slotEditTarget) return;
  const slotNum = Number(input.value.trim());
  if (!Number.isInteger(slotNum) || slotNum < 1 || slotNum > maxLockerSlot) {
    hint.textContent = '';
    return;
  }
  const holder = devicesData.find(d =>
    d && d.pm_number !== slotEditTarget.pm && Number(d.locker_slot) === slotNum
  );
  hint.textContent = holder
    ? `Slot ${slotNum} currently holds: ${holder.name || 'Unnamed'} (${holder.pm_number}) — saving will share this slot.`
    : `Slot ${slotNum} is currently free.`;
}


/**
 * Open the slot dialog for one device.
 *
 * @param {Object} target - { id, pm, name, current }.
 */
function openSlotDialog(target) {
  if (!target) return;
  slotEditTarget = target;
  const dialog = document.getElementById('slot-dialog');
  const pmEl = document.getElementById('slot-dialog-pm');
  const input = document.getElementById('slot-input');
  const nextFree = document.getElementById('slot-next-free');
  const err = document.getElementById('slot-dialog-error');
  const freeSlot = firstFreeDashboardSlot(target.pm);
  if (pmEl) pmEl.textContent = target.name ? `${target.pm} — ${target.name}` : target.pm;
  if (input) {
    input.max = String(maxLockerSlot);
    input.value = String(target.current || freeSlot || 1);
  }
  if (nextFree) {
    nextFree.disabled = freeSlot === null;
    nextFree.textContent = freeSlot === null ? 'No free slot' : `Next free (#${freeSlot})`;
  }
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  updateSlotDialogHint();
  if (dialog) dialog.hidden = false;
  if (input) {
    input.focus();
    input.select();
  }
}


/**
 * Hide the slot dialog without writing.
 */
function closeSlotDialog() {
  slotEditTarget = null;
  const dialog = document.getElementById('slot-dialog');
  if (dialog) dialog.hidden = true;
}


/**
 * Validate the typed slot and POST it. Errors stay visible; the tables
 * refresh only after a confirmed save.
 */
async function confirmSlotEdit() {
  const input = document.getElementById('slot-input');
  const err = document.getElementById('slot-dialog-error');
  const btn = document.getElementById('slot-confirm');
  // Capture the target now: closing the dialog mid-request must not
  // redirect the save or the status line.
  const target = slotEditTarget;
  if (!target || !input || slotInFlight) return;
  const slotNum = Number(input.value.trim());
  if (!Number.isInteger(slotNum) || slotNum < 1 || slotNum > maxLockerSlot) {
    if (err) {
      err.textContent = `Slot must be an integer between 1 and ${maxLockerSlot}.`;
      err.style.display = '';
    }
    return;
  }
  slotInFlight = true;
  if (btn) btn.disabled = true;
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  const byId = Number.isInteger(target.id) && target.id >= 1;
  try {
    const res = await fetch(byId ? `/api/dashboard/devices/${target.id}/slot` : '/api/dashboard/slot', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify(byId
        ? { locker_slot: slotNum }
        : { pm_number: target.pm, locker_slot: slotNum }),
    });
    if (!res.ok) {
      let detail = 'Could not change locker slot.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (err) {
        err.textContent = detail;
        err.style.display = '';
      }
      return;
    }
    closeSlotDialog();
    const overlay = document.getElementById('admin-overlay');
    const overlayOpen = !!(overlay && !overlay.hidden);
    if (overlayOpen) {
      const status = document.getElementById('admin-tag-status');
      if (status) status.textContent = `Moved ${target.pm} to slot ${slotNum}.`;
    }
    await Promise.all([
      fetchTables(),
      overlayOpen ? fetchAdminTables() : Promise.resolve(),
    ]);
  } catch (_) {
    if (err) {
      err.textContent = 'Could not change locker slot.';
      err.style.display = '';
    }
  } finally {
    slotInFlight = false;
    if (btn) btn.disabled = false;
  }
}


/**
 * Format the header clock as local HH:MM:SS.
 */
function tickClock() {
  const el = document.getElementById('dash-clock');
  if (!el) return;
  const now = new Date();
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  const ss = String(now.getSeconds()).padStart(2, '0');
  el.textContent = `${hh}:${mm}:${ss}`;
}


/**
 * Record a tap on the header clock. Five taps within 8s opens admin.
 */
async function checkAdminTapSequence() {
  const now = Date.now();
  adminTaps.push(now);
  while (adminTaps.length > 0 && (now - adminTaps[0]) > ADMIN_TAP_WINDOW) {
    adminTaps.shift();
  }
  if (adminTaps.length >= ADMIN_TAP_COUNT) {
    adminTaps.length = 0;
    const overlay = document.getElementById('admin-overlay');
    if (overlay && !overlay.hidden) closeAdminOverlay();
    else await openAdminOverlay();
  }
}


/**
 * Show the overlay and load users, logs, and locker tags.
 * Opened by the 5-tap clock shortcut.
 */
async function openAdminOverlay() {
  const overlay = document.getElementById('admin-overlay');
  if (overlay) overlay.hidden = false;
  const status = document.getElementById('admin-tag-status');
  if (status) status.textContent = '';
  fetchAdminTables();
}


/**
 * Hide the 5-tap overlay.
 */
function closeAdminOverlay() {
  const overlay = document.getElementById('admin-overlay');
  if (overlay) overlay.hidden = true;
}


/**
 * Load users, transactions, and locker rows for the overlay.
 * Does not re-copy Inventory Excel (the overlay does not show that table).
 */
async function fetchAdminTables() {
  const [usersRes, txRes, devicesRes] = await Promise.all([
    fetch('/api/dashboard/users').catch(() => null),
    fetch('/api/dashboard/transactions').catch(() => null),
    fetch('/api/dashboard/devices').catch(() => null),
  ]);
  try {
    usersData = usersRes && usersRes.ok ? await usersRes.json() : [];
  } catch (_) {
    usersData = [];
  }
  try {
    txData = txRes && txRes.ok ? await txRes.json() : [];
  } catch (_) {
    txData = [];
  }
  try {
    if (devicesRes && devicesRes.ok) devicesData = await devicesRes.json();
  } catch (_) { /* keep cached locker rows */ }
  renderAdminOverlay();
}


/**
 * Render users, transactions, and NFC actions in the 5-tap overlay.
 */
function renderAdminOverlay() {
  const usersBody = document.getElementById('admin-users-tbody');
  if (usersBody) {
    // Show every row (active, pending-card, and soft-deactivated); sort
    // active users first while preserving their relative order.
    const sortedUsers = [...usersData].sort((a, b) => Number(!!b.is_active) - Number(!!a.is_active));
    usersBody.innerHTML = sortedUsers.map(u => {
      const cardBadge = `<span class="user-card-badge ${u.has_card === false ? 'pending' : 'enrolled'}">${u.has_card === false ? 'Pending Card' : 'Card Enrolled'}</span>`;
      const statusBadge = u.is_active ? '' : '<span class="user-card-badge inactive">Inactive</span>';
      const loanBadge = (u.borrowed_count || 0) > 0
        ? `<span class="user-loan-badge">${u.borrowed_count} borrowed</span>`
        : '';
      const bindCard = u.has_card === false
        ? `<button type="button" class="admin-tag-btn admin-tag-bind" data-bind-user-name="${esc(u.display_name)}" data-bind-user-id="${u.id}" data-bind-user-active="${u.is_active ? '1' : '0'}">Bind card</button>`
        : '';
      const activeToggle = u.is_active
        ? `<button type="button" class="admin-tag-btn admin-user-remove" data-remove-id="${u.id}" data-remove-name="${esc(u.display_name)}">Deactivate</button>`
        : `<button type="button" class="admin-tag-btn admin-user-reactivate" data-reactivate-id="${u.id}" data-reactivate-name="${esc(u.display_name)}">Reactivate</button>`;
      return `
      <tr class="${u.is_active ? '' : 'user-row-inactive'}">
        <td>${esc(u.display_name)}${cardBadge}${statusBadge}${loanBadge}</td>
        <td>
          <div class="user-role-controls">
            <select class="user-role-select" data-role-id="${u.id}">
              <option value="user"${u.role === 'user' ? ' selected' : ''}>user</option>
              <option value="admin"${u.role === 'admin' ? ' selected' : ''}>admin</option>
            </select>
            <button type="button" class="admin-tag-btn" data-role-save-id="${u.id}">Save</button>
          </div>
        </td>
        <td>${u.is_active ? 'Yes' : 'No'}</td>
        <td>${esc(u.registered_at)}</td>
        <td>
          <div class="admin-user-actions">
            <div class="admin-action-group">
              ${bindCard}
              <button type="button" class="admin-tag-btn" data-rename-id="${u.id}" data-rename-name="${esc(u.display_name)}">Rename</button>
            </div>
            <div class="admin-action-group">
              ${activeToggle}
            </div>
            <div class="admin-action-group admin-action-danger">
              <button type="button" class="admin-tag-btn admin-user-delete" data-delete-user-id="${u.id}" data-delete-user-name="${esc(u.display_name)}">Delete</button>
            </div>
          </div>
        </td>
      </tr>
    `;
    }).join('');
  }

  renderAdminTransactions();

  const tagsBody = document.getElementById('admin-tags-tbody');
  if (!tagsBody) return;
  tagsBody.innerHTML = devicesData.map(d => {
    const tagged = !!d.has_tag;
    const bindLabel = tagged ? 'Replace tag' : 'Bind';
    const unbind = tagged
      ? `<button type="button" class="admin-tag-btn" data-unbind-pm="${esc(d.pm_number)}">Unbind</button>`
      : '';
    const slotAction = `<button type="button" class="admin-tag-btn" data-slot-id="${esc(d.id != null ? String(d.id) : '')}" data-slot-pm="${esc(d.pm_number)}" data-slot-name="${esc(d.name)}" data-slot-current="${esc(d.locker_slot != null ? String(d.locker_slot) : '')}">Slot</button>`;
    const ownerAction = `<button type="button" class="admin-tag-btn" data-pm="${esc(d.pm_number)}" data-owner="${esc(d.borrower_name || '')}" data-in-locker="1">Owner</button>`;
    const deleteAction = d.id != null
      ? `<button type="button" class="admin-tag-btn admin-device-delete" data-delete-device-id="${esc(String(d.id))}" data-delete-device-pm="${esc(d.pm_number)}" data-delete-device-name="${esc(d.name)}" data-delete-device-borrower="${esc(d.borrower_name || '')}">Delete Device</button>`
      : '';
    const deleteGroup = deleteAction
      ? `<div class="admin-action-group admin-action-danger">${deleteAction}</div>`
      : '';
    return `
      <tr>
        <td>${slotCell(d)}</td>
        <td>${esc(d.pm_number)}</td>
        <td>${esc(d.name)}</td>
        <td>${tagged ? 'Tagged' : 'No tag'}</td>
        <td>
          <div class="admin-row-actions">
            <div class="admin-action-group">
              <button type="button" class="admin-tag-btn admin-tag-bind" data-bind-pm="${esc(d.pm_number)}">${bindLabel}</button>
              ${unbind}
            </div>
            <div class="admin-action-group">
              ${slotAction}
              ${ownerAction}
            </div>
            ${deleteGroup}
          </div>
        </td>
      </tr>
    `;
  }).join('');
}


/**
 * Render the Transaction History table in the 5-tap overlay, applying the
 * live search filter (#admin-tx-search) and refreshing the row-count label.
 * Called from renderAdminOverlay() after each data refresh and directly from
 * the search input handler so typing does not rebuild the whole overlay or
 * drop input focus.
 */
function renderAdminTransactions() {
  const txBody = document.getElementById('admin-tx-tbody');
  if (!txBody) return;
  const q = (txQuery || '').trim().toLowerCase();
  const rows = q
    ? txData.filter(t => [
        t.pm_number, t.device_name, t.user_name, t.performed_by,
        t.transaction_type, t.notes, t.timestamp,
      ].some(v => v != null && String(v).toLowerCase().includes(q)))
    : txData;
  const count = document.getElementById('admin-tx-count');
  if (count) {
    count.textContent = q
      ? `Showing ${rows.length} of ${txData.length}`
      : `${txData.length} transactions`;
  }
  if (!rows.length) {
    txBody.innerHTML = `<tr><td colspan="7" class="empty">${q ? 'No matching transactions' : 'No transactions yet'}</td></tr>`;
    return;
  }
  txBody.innerHTML = rows.map(t => `
      <tr>
        <td>${esc(t.timestamp)}</td>
        <td>${esc(t.user_name)}</td>
        <td class="pm-cell">${esc(t.pm_number || '—')}</td>
        <td>${esc(t.device_name || '—')}</td>
        <td><span class="badge status-badge ${t.transaction_type === 'borrow' ? 'borrowed' : 'available'}">${esc(t.transaction_type)}</span></td>
        <td>${esc(t.performed_by || '—')}</td>
        <td>${esc(t.notes || '')}</td>
      </tr>
    `).join('');
}


/**
 * Arm a 60s bind window on the Pi; the sticker must be tapped at the kiosk.
 *
 * @param {string} pm - Locker PM number.
 */
async function armBind(pm) {
  const status = document.getElementById('admin-tag-status');
  if (status) status.textContent = '';
  try {
    const res = await fetch('/api/dashboard/bind-tag', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify({ pm_number: pm }),
    });
    let detail = 'Could not arm bind.';
    try {
      const body = await res.json();
      if (body && body.message) detail = String(body.message);
      else if (body && body.detail) detail = String(body.detail);
    } catch (_) { /* keep default */ }
    if (status) status.textContent = res.ok
      ? `${detail} (${pm})`
      : detail;
  } catch (_) {
    if (status) status.textContent = 'Could not arm bind.';
  }
}


/**
 * Clear the sticker HMAC for one locker PM.
 *
 * @param {string} pm - Locker PM number.
 */
async function unbindTag(pm) {
  const status = document.getElementById('admin-tag-status');
  if (status) status.textContent = '';
  try {
    const res = await fetch('/api/dashboard/unbind-tag', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify({ pm_number: pm }),
    });
    if (!res.ok) {
      let detail = 'Could not unbind.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = `Unbound ${pm}.`;
    await fetchAdminTables();
    renderDevices();
  } catch (_) {
    if (status) status.textContent = 'Could not unbind.';
  }
}


/**
 * Persist a role change for one user. The select shows the persisted role;
 * on failure it snaps back and the error stays readable next to the table.
 * @param {number} userId
 * @param {HTMLSelectElement} select
 * @param {HTMLButtonElement} btn
 */
async function saveUserRole(userId, select, btn) {
  const status = document.getElementById('admin-users-status');
  const persisted = usersData.find(u => u.id === userId)?.role;
  if (persisted === select.value) return;  // no change chosen — nothing to do
  const u = usersData.find(x => x.id === userId);
  if (!window.confirm(`Set role of ${u ? u.display_name : 'user'} to "${select.value}"?`)) {
    if (persisted) select.value = persisted;
    return;
  }
  if (status) status.textContent = '';
  select.disabled = true;
  btn.disabled = true;
  try {
    const res = await fetch(`/api/dashboard/users/${userId}/role`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: select.value }),
    });
    if (!res.ok) {
      let detail = 'Could not change role.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (persisted) select.value = persisted;
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = 'Role updated.';
    await fetchAdminTables();
  } catch (_) {
    if (persisted) select.value = persisted;
    if (status) status.textContent = 'Could not change role.';
  } finally {
    select.disabled = false;
    btn.disabled = false;
  }
}

/**
 * Open the rename dialog for one registered user.
 *
 * @param {number} id - User id.
 * @param {string} current - Current display name to prefill.
 */
function openRenameDialog(id, current) {
  renameUserId = id;
  const dialog = document.getElementById('rename-dialog');
  const input = document.getElementById('rename-input');
  const err = document.getElementById('rename-dialog-error');
  if (input) input.value = current || '';
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  if (dialog) dialog.hidden = false;
  if (input) {
    input.focus();
    input.select();
  }
}


/**
 * Hide the rename dialog without writing.
 */
function closeRenameDialog() {
  renameUserId = null;
  const dialog = document.getElementById('rename-dialog');
  if (dialog) dialog.hidden = true;
}


/**
 * Confirm the rename and POST it. Errors stay visible; the typed value is
 * kept so a retry does not retype.
 */
async function confirmRename() {
  const input = document.getElementById('rename-input');
  const err = document.getElementById('rename-dialog-error');
  const btn = document.getElementById('rename-confirm');
  // Capture the target id now: cancel/close mid-request must not write the
  // response to whatever the dialog later opens for.
  const userId = renameUserId;
  if (userId == null || !input || renameInFlight) return;
  const name = input.value.trim();
  renameInFlight = true;
  if (btn) btn.disabled = true;
  if (err) {
    err.textContent = '';
    err.style.display = 'none';
  }
  try {
    const res = await fetch(`/api/dashboard/users/${userId}/name`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: name }),
    });
    if (!res.ok) {
      let detail = 'Could not rename.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (err) {
        err.textContent = detail;
        err.style.display = '';
      }
      return;
    }
    closeRenameDialog();
    await Promise.all([fetchAdminTables(), fetchTables(), fetchOwners()]);
  } catch (_) {
    if (err) {
      err.textContent = 'Could not rename.';
      err.style.display = '';
    }
  } finally {
    renameInFlight = false;
    if (btn) btn.disabled = false;
  }
}


/**
 * Soft-remove a user after explicit confirmation. Failures keep the row.
 * @param {number} userId
 * @param {string} name
 * @param {HTMLButtonElement} btn
 */
async function removeUser(userId, name, btn) {
  const status = document.getElementById('admin-users-status');
  if (!window.confirm(`Disable access for ${name}? Loan history is kept.`)) return;
  if (status) status.textContent = '';
  btn.disabled = true;
  try {
    const res = await fetch(`/api/dashboard/users/${userId}/remove`, { method: 'POST' });
    if (!res.ok) {
      let detail = 'Could not remove user.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = `${name} removed.`;
    await fetchAdminTables();
  } catch (_) {
    if (status) status.textContent = 'Could not remove user.';
  } finally {
    btn.disabled = false;
  }
}


/**
 * Reactivate a soft-deactivated user row. Failures keep the row inactive.
 * @param {number} userId
 * @param {string} name
 * @param {HTMLButtonElement} btn
 */
async function reactivateUser(userId, name, btn) {
  const status = document.getElementById('admin-users-status');
  if (status) status.textContent = '';
  btn.disabled = true;
  try {
    const res = await fetch(`/api/dashboard/users/${userId}/reactivate`, { method: 'POST' });
    if (!res.ok) {
      let detail = 'Could not reactivate user.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = `${name} reactivated.`;
    await Promise.all([fetchAdminTables(), fetchTables(), fetchOwners()]);
  } catch (_) {
    if (status) status.textContent = 'Could not reactivate user.';
  } finally {
    btn.disabled = false;
  }
}


/**
 * Permanently delete a user row after explicit confirmation. Any devices
 * assigned to the row are unlinked or merged server-side; failures keep it.
 * @param {number} userId
 * @param {string} name
 * @param {HTMLButtonElement} btn
 */
async function deleteUserPermanently(userId, name, btn) {
  const status = document.getElementById('admin-users-status');
  if (!window.confirm(`Permanently delete user '${name}' from the database? Any devices assigned to this row will be unlinked or merged.`)) return;
  if (status) status.textContent = '';
  btn.disabled = true;
  try {
    const res = await fetch(`/api/dashboard/users/${userId}/delete`, {
      method: 'POST',
      headers: dashboardJsonHeaders(),
    });
    if (!res.ok) {
      let detail = 'Could not delete user.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = `${name} permanently deleted.`;
    await Promise.all([fetchAdminTables(), fetchTables(), fetchOwners()]);
  } catch (_) {
    if (status) status.textContent = 'Could not delete user.';
  } finally {
    btn.disabled = false;
  }
}


/**
 * Permanently delete a registered locker device from SQLite after confirmation.
 * Frees its locker slot and NFC tag and refreshes Admin, Locker, and Inventory tables.
 *
 * @param {number} deviceId - Primary key of the device.
 * @param {string} pm - Equipment PM number.
 * @param {string} name - Device display name.
 * @param {HTMLButtonElement} btn - Button that triggered the action.
 * @param {string} [borrower] - Current borrower display name when the device is on loan.
 * @returns {Promise<void>}
 */
async function deleteDevicePermanently(deviceId, pm, name, btn, borrower) {
  const status = document.getElementById('admin-tag-status');
  const label = name ? `${name} (${pm})` : pm;
  const holder = borrower || (devicesData.find(d => d.id === deviceId)?.borrower_name) || '';
  const loanNote = holder ? ` It is currently borrowed by ${holder}.` : '';
  if (!window.confirm(`Delete ${label} from the locker database?${loanNote} Its slot and NFC tag will be freed.`)) return;
  if (status) status.textContent = '';
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(`/api/dashboard/devices/${deviceId}/delete`, {
      method: 'POST',
      headers: dashboardJsonHeaders(),
    });
    if (!res.ok) {
      let detail = 'Could not delete device.';
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch (_) { /* keep default */ }
      if (status) status.textContent = detail;
      return;
    }
    if (status) status.textContent = `Deleted ${label}.`;
    await Promise.all([fetchAdminTables(), fetchTables()]);
  } catch (_) {
    if (status) status.textContent = 'Could not delete device.';
  } finally {
    if (btn) btn.disabled = false;
  }
}


/** Poll timer for a dashboard-armed user card enrollment window. */
let userBindPollTimer = 0;


/**
 * Arm a 60s card-enrollment window for a cardless ("Pending Card") user.
 * The work card must be tapped on the locker reader within the window; the
 * tap claims the existing cardless user row. Status polls until the window
 * resolves so the outcome is visible without leaving the overlay.
 *
 * @param {string} displayName - Display name of the cardless user.
 * @param {number|null} [userId] - User id, when known (used to reactivate).
 * @param {boolean} [isActive] - False when the row is soft-deactivated.
 * @returns {Promise<void>}
 */
async function armUserCardBind(displayName, userId, isActive) {
  const status = document.getElementById('admin-users-status');
  if (!displayName) return;
  clearTimeout(userBindPollTimer);
  if (status) status.textContent = '';
  try {
    // A soft-deactivated cardless row must be active before registration.
    if (userId != null && isActive === false) {
      const reactivateRes = await fetch(`/api/dashboard/users/${userId}/reactivate`, { method: 'POST' });
      if (!reactivateRes.ok) {
        let detail = 'Could not reactivate user.';
        try {
          const body = await reactivateRes.json();
          if (body && body.detail) detail = String(body.detail);
        } catch (_) { /* keep default */ }
        if (status) status.textContent = detail;
        return;
      }
    }
    const res = await fetch('/api/dashboard/users/register', {
      method: 'POST',
      headers: dashboardJsonHeaders(),
      body: JSON.stringify({ display_name: displayName }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (status) status.textContent = String(body.detail || 'Could not arm card binding.');
      return;
    }
    if (status) {
      status.textContent = `Tap ${displayName}'s card on the locker reader within ${body.expires_in || 60}s.`;
    }
    pollUserCardBind(String(body.enrollment_id || ''), displayName);
  } catch (_) {
    if (status) status.textContent = 'Could not arm card binding.';
  }
}


/**
 * Poll a dashboard-armed enrollment window until it leaves 'pending'.
 * Stops when the overlay closes or the token is gone.
 *
 * @param {string} token - enrollment_id returned by the arm POST.
 * @param {string} displayName - Name being enrolled (for status text).
 * @returns {Promise<void>}
 */
async function pollUserCardBind(token, displayName) {
  if (!token) return;
  const overlay = document.getElementById('admin-overlay');
  if (overlay && overlay.hidden) return;
  const status = document.getElementById('admin-users-status');
  try {
    const res = await fetch(`/api/dashboard/users/register/${token}`);
    if (res.status === 404) return;
    if (!res.ok) return;
    const body = await res.json().catch(() => ({}));
    if (body.state === 'pending') {
      userBindPollTimer = setTimeout(() => pollUserCardBind(token, displayName), 2000);
      return;
    }
    if (body.state === 'success') {
      if (status) status.textContent = `Card enrolled for ${displayName}.`;
      await Promise.all([fetchAdminTables(), fetchOwners()]);
      return;
    }
    if (status && body.message) status.textContent = String(body.message);
  } catch (_) { /* keep the arm message */ }
}


/* ── Event wiring ─────────────────────────────────────────────────────────── */

/**
 * Wire tabs, sort headers, Locker filters, Inventory search, and Inventory owner edit.
 */
function initEvents() {
  document.querySelectorAll('.tab-btn').forEach(btn => {
    btn.addEventListener('click', () => showTab(btn.dataset.tab));
  });

  document.querySelectorAll('#inventory-table th[data-sort]').forEach(th => {
    th.addEventListener('click', () => handleSort('inventory', th.dataset.sort));
  });
  document.querySelectorAll('#devices-table th[data-sort]').forEach(th => {
    th.addEventListener('click', () => handleSort('devices', th.dataset.sort));
  });

  document.querySelectorAll('#status-filters .filter-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#status-filters .filter-btn').forEach(b =>
        b.classList.remove('active')
      );
      btn.classList.add('active');
      activeFilter = btn.dataset.filter;
      renderDevices();
    });
  });

  const search = document.getElementById('inventory-search');
  if (search) {
    search.addEventListener('input', () => {
      inventoryQuery = search.value;
      clearTimeout(inventorySearchTimer);
      inventorySearchTimer = setTimeout(renderInventory, SEARCH_DEBOUNCE_MS);
    });
  }

  const txSearch = document.getElementById('admin-tx-search');
  if (txSearch) {
    txSearch.addEventListener('input', () => {
      txQuery = txSearch.value;
      renderAdminTransactions();
    });
  }

  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.owner-btn, button[data-owner]');
    if (btn) {
      openOwnerDialog(btn.dataset.pm || '', btn.dataset.owner || '', btn.dataset.inLocker === '1');
    }
    const slotOpen = e.target.closest('[data-slot-pm]');
    if (slotOpen) {
      openSlotDialog({
        id: slotOpen.dataset.slotId ? Number(slotOpen.dataset.slotId) : null,
        pm: slotOpen.dataset.slotPm || '',
        name: slotOpen.dataset.slotName || '',
        current: slotOpen.dataset.slotCurrent ? Number(slotOpen.dataset.slotCurrent) : null,
      });
    }
    const bindBtn = e.target.closest('[data-bind-pm]');
    if (bindBtn) armBind(bindBtn.dataset.bindPm || '');
    const unbindBtn = e.target.closest('[data-unbind-pm]');
    if (unbindBtn) unbindTag(unbindBtn.dataset.unbindPm || '');
    const renameBtn = e.target.closest('[data-rename-id]');
    if (renameBtn) openRenameDialog(Number(renameBtn.dataset.renameId), renameBtn.dataset.renameName || '');
    const roleBtn = e.target.closest('[data-role-save-id]');
    if (roleBtn) {
      const uid = Number(roleBtn.dataset.roleSaveId);
      const sel = adminOverlay.querySelector(`select[data-role-id="${uid}"]`);
      if (sel) saveUserRole(uid, sel, roleBtn);
    }
    const removeBtn = e.target.closest('[data-remove-id]');
    if (removeBtn) removeUser(Number(removeBtn.dataset.removeId),
                              removeBtn.dataset.removeName || 'user', removeBtn);
    const reactivateBtn = e.target.closest('[data-reactivate-id]');
    if (reactivateBtn) reactivateUser(Number(reactivateBtn.dataset.reactivateId),
                                       reactivateBtn.dataset.reactivateName || 'user', reactivateBtn);
    const deleteUserBtn = e.target.closest('[data-delete-user-id]');
    if (deleteUserBtn) deleteUserPermanently(Number(deleteUserBtn.dataset.deleteUserId),
                                             deleteUserBtn.dataset.deleteUserName || 'user', deleteUserBtn);
    const deleteDeviceBtn = e.target.closest('[data-delete-device-id]');
    if (deleteDeviceBtn) {
      deleteDevicePermanently(
        Number(deleteDeviceBtn.dataset.deleteDeviceId),
        deleteDeviceBtn.dataset.deleteDevicePm || '',
        deleteDeviceBtn.dataset.deleteDeviceName || '',
        deleteDeviceBtn,
        deleteDeviceBtn.dataset.deleteDeviceBorrower || ''
      );
    }
    const bindUserBtn = e.target.closest('[data-bind-user-name]');
    if (bindUserBtn) armUserCardBind(bindUserBtn.dataset.bindUserName || '',
                                     bindUserBtn.dataset.bindUserId ? Number(bindUserBtn.dataset.bindUserId) : null,
                                     bindUserBtn.dataset.bindUserActive !== '0');
  });

  const cancel = document.getElementById('owner-cancel');
  if (cancel) cancel.addEventListener('click', closeOwnerDialog);

  const confirmBtn = document.getElementById('owner-confirm');
  if (confirmBtn) confirmBtn.addEventListener('click', () => confirmOwnerEdit());

  const returnLockerBtn = document.getElementById('owner-return-locker');
  if (returnLockerBtn) {
    returnLockerBtn.addEventListener('click', () => {
      // One-click return: blank owner means Available back in the locker.
      const input = document.getElementById('owner-input');
      if (input) input.value = '';
      confirmOwnerEdit();
    });
  }

  const dialog = document.getElementById('owner-dialog');
  if (dialog) {
    dialog.addEventListener('click', (e) => {
      if (e.target === dialog) closeOwnerDialog();
    });
  }

  const clock = document.getElementById('dash-clock');
  if (clock) {
    clock.addEventListener('click', (e) => {
      e.stopPropagation();
      checkAdminTapSequence();
    });
  }

  const adminClose = document.getElementById('admin-overlay-close');
  if (adminClose) adminClose.addEventListener('click', closeAdminOverlay);

  const adminOverlay = document.getElementById('admin-overlay');
  if (adminOverlay) {
    adminOverlay.addEventListener('click', (e) => {
      if (e.target === adminOverlay) closeAdminOverlay();
    });
  }

  const renameCancel = document.getElementById('rename-cancel');
  if (renameCancel) renameCancel.addEventListener('click', closeRenameDialog);

  const renameConfirm = document.getElementById('rename-confirm');
  if (renameConfirm) renameConfirm.addEventListener('click', () => confirmRename());

  const renameInput = document.getElementById('rename-input');
  if (renameInput) {
    renameInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') confirmRename();
    });
  }

  const renameDialog = document.getElementById('rename-dialog');
  if (renameDialog) {
    renameDialog.addEventListener('click', (e) => {
      if (e.target === renameDialog) closeRenameDialog();
    });
  }

  const slotCancel = document.getElementById('slot-cancel');
  if (slotCancel) slotCancel.addEventListener('click', closeSlotDialog);

  const slotConfirmBtn = document.getElementById('slot-confirm');
  if (slotConfirmBtn) slotConfirmBtn.addEventListener('click', () => confirmSlotEdit());

  const slotNextFree = document.getElementById('slot-next-free');
  if (slotNextFree) {
    slotNextFree.addEventListener('click', () => {
      const input = document.getElementById('slot-input');
      if (!input || !slotEditTarget) return;
      const freeSlot = firstFreeDashboardSlot(slotEditTarget.pm);
      if (freeSlot === null) return;
      input.value = String(freeSlot);
      updateSlotDialogHint();
    });
  }

  const slotInput = document.getElementById('slot-input');
  if (slotInput) {
    slotInput.addEventListener('input', updateSlotDialogHint);
    slotInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') confirmSlotEdit();
    });
  }

  const slotDialog = document.getElementById('slot-dialog');
  if (slotDialog) {
    slotDialog.addEventListener('click', (e) => {
      if (e.target === slotDialog) closeSlotDialog();
    });
  }
}


/* ── Initialisation ───────────────────────────────────────────────────────── */

document.addEventListener('DOMContentLoaded', () => {
  initEvents();
  loadSiteConfig();
  fetchTables();
  fetchDisplay();
  tickClock();
  setInterval(tickClock, 1000);
  setInterval(fetchTables, REFRESH_MS);
  setInterval(fetchDisplay, DISPLAY_MS);
  syncServerClock();
  setInterval(syncServerClock, TIME_SYNC_MS);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      fetchTables();
      fetchDisplay();
      syncServerClock();
    }
  });
});
