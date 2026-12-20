'use strict';
const $ = (id) => document.getElementById(id);

// h('div', {class: 'x', onclick: fn}, child, 'text', ...): builds an element; text is never parsed as HTML.
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  put(el, children, true);
  return el;
}
// Replaces (or adds to) an element's children; nested lists are fine, and null and false are left out.
function put(el, children, add) {
  const list = children.flat(Infinity).filter((c) => c != null && c !== false);
  if (add) el.append(...list); else el.replaceChildren(...list);
}
const badge = (text, kind) => h('span', {class: 'badge ' + (kind || '')}, text);
// A table in its scrolling wrapper (every list): head is a list of column names.
const table = (head, rows) => h('div', {class: 'table-wrap'}, h('table', null,
  h('thead', null, h('tr', null, head.map((c) => h('th', null, c)))), h('tbody', null, rows)));
const sub = (text) => h('span', {class: 'sub small muted'}, text);

async function api(path, body) {
  const opts = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
  let res;
  try { res = await fetch(path, opts); } catch (e) { throw new Error('The server did not answer.'); }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== '/api/login') { showLogin(); throw new Error('Sign in again.'); }
  if (res.status === 403 && data.must_change) { showChoose(true); throw new Error(data.error); }
  if (!res.ok) throw new Error(data.error || 'The server answered ' + res.status + '.');
  return data;
}

function say(id, text) {
  const el = $(id);
  el.textContent = text || '';
  el.hidden = !text;
  if (text && id === 'notice') setTimeout(() => { if (el.textContent === text) el.hidden = true; }, 6000);
}
// Runs an action from a button: disables it meanwhile, shows the error or a notice, reloads.
async function act(button, fn, done) {
  say('error', ''); say('notice', '');
  if (button) button.disabled = true;
  try { await fn(); if (done) say('notice', done); await load(); }
  catch (e) { say('error', e.message); }
  finally { if (button) button.disabled = false; }
}

// Which of the three screens shows: sign in, choose a password, or the frame.
function screen(which) {
  for (const id of ['login', 'choose', 'app']) $(id).hidden = id !== which;
}
function showLogin() { screen('login'); $('login-password').focus(); }
// forced: after signing in with the generated password; otherwise from Settings.
function showChoose(forced) {
  screen('choose');
  $('choose-title').textContent = forced ? 'Choose your password' : 'Change your password';
  $('choose-intro').hidden = !forced;
  $('choose-save').textContent = forced ? 'Save and go on' : 'Save';
  $('choose-cancel').hidden = forced;
  say('choose-error', '');
  $('pw-current').focus();
}

// --- pages (one HTML file; the address's #fragment picks the page) -----------
// Each page's name in the window's title bar, as the sidebar says it; every Settings tab is "Settings".
const PAGES = {printers: 'Printers', scanners: 'Scanners', raven: 'Raven Compact', usb: 'USB devices', services: 'Services',
  tailscale: 'Tailscale', 'settings/account': 'Settings', 'settings/appearance': 'Settings', 'settings/backups': 'Settings',
  'settings/updates': 'Settings'};
// Older addresses: #settings opens its first tab, #updates the Updates tab.
const ALIASES = {settings: 'settings/account', updates: 'settings/updates'};
function currentPage() {
  let page = location.hash.slice(1);
  page = ALIASES[page] || page;
  return page in PAGES ? page : 'printers';
}
function showPage() {
  const page = currentPage();
  for (const sec of document.querySelectorAll('section[data-page]')) sec.hidden = sec.dataset.page !== page;
  const settings = page.startsWith('settings/');
  $('settings-tabs').hidden = !settings;
  for (const a of $('settings-tabs').querySelectorAll('a')) {
    if (a.getAttribute('href') === '#' + page) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  // The sidebar marks Settings on every tab but Updates, where Updates is.
  const mark = page === 'settings/updates' ? 'updates' : settings ? 'settings' : page;
  for (const a of document.querySelectorAll('.sidebar a[href^="#"]:not(.brand)')) {
    if (a.dataset.page === mark) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
  }
  $('win-title').textContent = PAGES[page];
  const shell = $('app');
  shell.classList.remove('menu-open');
  shell.querySelector('.menu-toggle').setAttribute('aria-expanded', 'false');
  document.title = PAGES[page] + ' · ' + (current ? current.hostname : 'Print server');
  say('error', '');
}
// Opening a page (even the one the closed window showed) brings the window back, at the top.
function openPage() {
  $('window').hidden = false;
  showPage();
  $('win-body').scrollTop = 0;
}
addEventListener('hashchange', openPage);
for (const a of document.querySelectorAll('.sidebar a[href^="#"]')) a.addEventListener('click', () => { $('window').hidden = false; });

let current = null;

async function load() {
  const s = await api('/api/state');
  current = s;
  screen('app');
  $('addresses').textContent = [s.hostname].concat(s.addresses).join('  ·  ');
  $('scan-link').href = 'http://' + location.hostname + ':8090/';
  renderPrinters(s.printers);
  renderUsb(s.usb);
  renderServices(s.services);
  renderTailscale(s.tailscale);
  renderOutside(s.outside_access, s.outside_conf);
  renderUpdate(s.update);
  renderRaven(s.raven);
  renderBackup(s.backup);
  showPage();
}

// --- Raven Compact calibration ---------------------------------------------
const FLAT_LABELS = {warmup: 'Warm-up scan (thrown away)', color1: 'First colour scan', color2: 'Second colour scan', gray: 'Gray scan'};

// One sheet through the scanner: the button is busy until the scan is back.
async function ravenScan(button, path, body, done) {
  say('error', ''); say('notice', '');
  const label = button.textContent;
  button.disabled = true; button.textContent = 'Scanning…';
  try {
    const r = await api(path, body);
    if (r.report) { $('raven-report').textContent = r.report; $('raven-report').hidden = false; }
    say('notice', typeof done === 'function' ? done(r) : done);
    await load();
  } catch (e) { say('error', e.message); }
  button.disabled = false; button.textContent = label;
}

function renderRaven(r) {
  const show = !!(r && (r.backend || r.connected));
  $('nav-raven').hidden = !show;
  if (!show) { if (location.hash === '#raven') location.hash = '#printers'; return; }
  const when = (t) => new Date(t).toLocaleString();
  put($('raven-status'), [h('p', {class: 'badges'},
    r.connected ? badge('connected', 'ok') : badge('not connected', 'warn'),
    r.backend ? badge('driver ' + r.backend, 'ok') : badge('no driver: install the latest update', 'danger'),
    r.flatfield ? badge('brightness calibrated', 'ok') : badge('brightness not calibrated', 'warn'),
    r.fringe.length ? badge('fringes calibrated', 'ok') : badge('fringes not calibrated', 'warn')),
    !r.connected && h('div', {class: 'notice warn'}, 'Switch the scanner\'s Wi-Fi off, connect it by USB, then press "Rescan devices" on USB devices.')]);
  const ready = r.connected && r.backend;
  $('raven-preview').disabled = !ready;

  const next = r.flat_next;
  put($('raven-flat'), [
    h('ol', {class: 'steps'}, r.flat_steps.map((s) => h('li', {class: r.flat_done.includes(s) ? 'done' : s === next ? 'next' : ''},
      FLAT_LABELS[s] + (r.flat_done.includes(s) ? ' ✓' : '')))),
    h('div', {class: 'toolbar'},
      h('button', {class: 'primary', type: 'button', disabled: !ready, onclick: (e) => ravenScan(e.target, '/api/raven/flatfield', {step: next},
        (res) => res.finished ? 'Brightness calibration saved. It applies to every scan from now on.' : 'Scan accepted. Feed the blank sheet again for the next step.')},
        'Scan the blank sheet (' + (r.flat_done.length + 1) + ' of ' + r.flat_steps.length + ')'),
      r.flat_done.length ? h('button', {type: 'button', onclick: (e) => act(e.target, () => api('/api/raven/flatfield/restart', {}))}, 'Start over') : null,
      r.flatfield ? h('button', {class: 'danger', type: 'button', onclick: (e) => { if (confirm('Remove the brightness calibration?')) act(e.target, () => api('/api/raven/reset', {what: 'flatfield'}), 'Brightness calibration removed.'); }}, 'Remove calibration') : null),
    r.flatfield && h('p', {class: 'small muted'}, 'Calibrated ' + when(r.flatfield) + '. Calibrate again whenever colours drift.')]);

  const have = new Map(r.fringe.map((f) => [f.dpi, f]));
  put($('raven-fringe'), [
    h('div', {class: 'toolbar'}, r.fringe_dpis.map((dpi) => h('button', {type: 'button', disabled: !ready, onclick: (e) => ravenScan(e.target, '/api/raven/fringe', {dpi}, 'Fringe correction for ' + dpi + ' dpi saved.')},
      'Scan the text page at ' + dpi + ' dpi' + (have.has(dpi) ? ' ✓' : ''))),
      r.fringe.length ? h('button', {class: 'danger', type: 'button', onclick: (e) => { if (confirm('Remove the fringe calibration?')) act(e.target, () => api('/api/raven/reset', {what: 'fringe'}), 'Fringe calibration removed.'); }}, 'Remove calibration') : null),
    r.fringe.length ? h('p', {class: 'small muted'}, 'Saved: ' + r.fringe.map((f) => f.dpi + ' dpi (red ' + f.red.toFixed(2) + ', blue ' + f.blue.toFixed(2) + ' lines)').join(' · ')) : null]);

  const img = $('raven-image');
  img.hidden = !r.preview;
  if (r.preview) img.src = '/api/raven/preview.png?t=' + encodeURIComponent(r.preview);
}

function renderPrinters(list) {
  const box = $('printers');
  if (!list.length) { box.replaceChildren(h('div', {class: 'card empty'}, 'No printers yet. "Add a printer" lists the ones this server can see.')); return; }
  box.replaceChildren(table(['Printer', 'State', ''], list.map((p) => {
    const post = (action, done) => (e) => act(e.target, () => api('/api/printers/' + encodeURIComponent(p.name) + '/' + action, {}), done);
    const state = p.state === 'paused' ? badge('paused', 'warn') : p.state === 'printing' ? badge('printing', 'ok') : badge('ready', 'ok');
    return h('tr', null,
      h('td', null, h('strong', null, p.description || p.name),
        sub(p.name + (p.location ? ' · ' + p.location : '') + (p.model ? ' · ' + p.model : '')),
        sub(p.uri), p.detail && sub(p.detail)),
      h('td', null, state, p.default && badge('default'), p.shared ? badge('shared') : badge('not shared', 'warn'),
        p.jobs ? badge(p.jobs + (p.jobs === 1 ? ' job' : ' jobs') + ' waiting') : null),
      h('td', null, h('div', {class: 'actions'},
        h('button', {type: 'button', onclick: post('test', 'Test page sent to ' + p.name + '.')}, 'Test page'),
        p.state === 'paused' ? h('button', {type: 'button', onclick: post('resume')}, 'Resume') : h('button', {type: 'button', onclick: post('pause')}, 'Pause'),
        h('button', {type: 'button', onclick: post(p.shared ? 'unshare' : 'share')}, p.shared ? 'Stop sharing' : 'Share'),
        !p.default && h('button', {type: 'button', onclick: post('default')}, 'Make default'),
        p.jobs ? h('button', {type: 'button', onclick: post('cancel')}, 'Cancel jobs') : null,
        h('button', {class: 'danger', type: 'button', onclick: (e) => { if (confirm('Remove the printer "' + p.name + '"?')) post('delete', 'Removed ' + p.name + '.')(e); }}, 'Remove'))));
  })));
}

function renderUsb(usb) {
  const box = $('usb');
  if (!usb.passed_in) {
    box.replaceChildren(h('div', {class: 'notice error'}, 'No USB devices are passed into this container. On the Proxmox host run pve-printserver-setup.sh <ctid>, then restart the container.'));
  } else if (!usb.devices.length) {
    box.replaceChildren(h('div', {class: 'card empty'}, 'Nothing is plugged in (or the host passes nothing through).'));
  } else {
    box.replaceChildren(table(['Device', 'ID', 'Usable'], usb.devices.map((d) => h('tr', null,
      h('td', null, h('strong', null, d.label),
        !d.usable && sub('The host has not opened this device to the container: on the host run  sh pve-printserver-setup.sh <ctid> ' + d.vendor + '  and replug it.')),
      h('td', {class: 'mono'}, d.id),
      h('td', null, d.usable ? badge('usable', 'ok') : badge('not usable', 'danger'))))));
  }
}

function renderServices(list) {
  $('services').replaceChildren(table(['Service', 'State', ''], list.map((s) => h('tr', null,
    h('td', {class: 'mono'}, s.unit),
    h('td', null, badge(s.state, s.state === 'active' ? 'ok' : s.state === 'inactive' ? 'warn' : 'danger')),
    h('td', null, h('div', {class: 'actions'},
      h('button', {type: 'button', title: 'Show its last log lines', onclick: async (e) => {
        e.target.disabled = true;
        try { const r = await api('/api/logs?unit=' + encodeURIComponent(s.unit)); $('logs').textContent = r.text || 'No log lines.'; $('logs').hidden = false; }
        catch (err) { say('error', err.message); }
        e.target.disabled = false;
      }}, 'Log'),
      h('button', {type: 'button', onclick: (e) => act(e.target, () => api('/api/services/' + s.unit + '/restart', {}), 'Restarted ' + s.unit + '.')}, 'Restart')))))));
}

function renderTailscale(t) {
  const box = $('tailscale');
  if (t.state === 'no-device') box.replaceChildren(h('p', {class: 'muted'}, 'Not available: the Proxmox host has not passed /dev/net/tun into this container (pve-printserver-setup.sh does that).'));
  else if (t.state === 'Running') box.replaceChildren(h('p', null, badge('connected', 'ok'), ' as ', h('strong', null, t.name || '?'), ' · ' + t.addresses.join(' · ')),
    h('p', {class: 'small muted'}, 'From your tailnet: this page at https://' + (t.name || '<name>') + '/ , printers at ipp://' + (t.name || '<name>') + ':631/printers/<printer name>'));
  else box.replaceChildren(h('p', null, 'Not connected. In the container run ', h('span', {class: 'mono'}, 'tailscale up'), ' and open the link it prints.'));
}

function renderOutside(o, conf) {
  $('outside').replaceChildren(h('h2', null, 'Outside access'),
    o ? h('p', null, badge('checked through Pocket ID', 'ok'), ' Requests from the gateway at ', h('span', {class: 'mono'}, o.gateway_ip),
          ' need a sign-in at ' + o.issuer + ' by a user in the group ', h('span', {class: 'mono'}, o.group), ', then this page\'s own password.')
      : h('p', null, 'Not published: this page is reached only on this network and your tailnet.'),
    h('p', {class: 'small muted'}, 'Set from the Proxmox host in ', h('span', {class: 'mono'}, conf), ', not here.'));
}

// --- Updates: the page asks, printserver-update (root) does --------------------
function renderUpdate(u) {
  const running = u.running;
  const kind = running ? '' : u.state === 'error' ? 'error' : u.state === 'available' ? 'warn' : u.state === 'ok' ? 'ok' : '';
  const text = running ? (u.state === 'running' && u.message ? u.message : 'Looking for a new release…')
    : u.message || 'No update check has run yet.';
  put($('update-notice'), [h('div', {class: 'notice ' + kind, role: 'status'}, text,
    u.state === 'available' && !running ? ' Press "Check now" to install it.' : null)]);
  $('update-installed').textContent = u.installed || 'unknown';
  $('update-latest').textContent = u.latest || '–';
  $('update-checked').textContent = u.checked_at ? new Date(u.checked_at).toLocaleString() : 'never';
  $('update-run').disabled = running;
  $('update-run').textContent = running ? 'Working…' : 'Check now';
  $('update-auto').checked = !!u.auto;
  $('token-state').textContent = u.token === 'pending' ? 'Handing the token to the updater…' : u.token === 'saved' ? 'A token is saved.' : 'No token is saved.';
  $('token-clear').hidden = u.token !== 'saved';
  if (running) waitForUpdate();
}

let waiting = null;
// While the updater works, follow it; the admin page restarts when a new version is installed.
function waitForUpdate() {
  if (waiting) return;
  const was = current && current.update.installed;
  let tries = 0;
  waiting = setInterval(async () => {
    tries += 1;
    try {
      const s = await fetch('/api/state').then((r) => (r.ok ? r.json() : null));
      if (!s) return;
      if (s.update.installed !== was) { clearInterval(waiting); location.reload(); return; }
      current = s;
      if (!s.update.running || tries > 400) { clearInterval(waiting); waiting = null; renderUpdate(s.update); return; }
      renderUpdate(s.update);
    } catch (e) { /* the page is restarting */ }
  }, 3000);
}

// --- Settings → Backups: the page saves and asks, printserver-backup (root) does ---
let backupFilled = false;
let backupListed = false;
const BACKUP_FIELDS = {server: 'backup-server', export: 'backup-export', directory: 'backup-directory', uid: 'backup-uid', gid: 'backup-gid', keep_days: 'backup-keep'};
function backupForm() {
  const f = {};
  for (const [k, id] of Object.entries(BACKUP_FIELDS)) f[k] = ['uid', 'gid', 'keep_days'].includes(k) ? Number($(id).value) : $(id).value.trim();
  return f;
}
let backupFolder = '';
function backupLabel() {
  const f = backupForm();
  const sub = f.directory ? '/' + f.directory.replace(/^\/+/, '') : '';
  $('backup-label').textContent = backupFolder ? backupFolder + sub : (f.server || 'server') + ':' + (f.export || '/export') + sub;
}
function renderBackup(b) {
  if (!b) return;
  // The backup folder the Proxmox host passes in (/backup): only the folder inside it and the days count.
  backupFolder = (b.settings && b.settings.folder) || '';
  for (const el of document.querySelectorAll('#backups .nfs-only')) el.hidden = !!backupFolder;
  for (const id of ['backup-server', 'backup-export']) $(id).required = !backupFolder;
  $('backup-folder-note').hidden = !backupFolder;
  $('backup-folder-none').hidden = !!backupFolder;
  $('backup-folder-path').textContent = backupFolder || '/backup';
  $('backup-directory-label').textContent = backupFolder ? 'Folder inside it' : 'Folder in the export';
  if (!backupFilled && b.settings) {
    for (const [k, id] of Object.entries(BACKUP_FIELDS)) if (b.settings[k] != null) $(id).value = b.settings[k];
    backupFilled = true;
  }
  backupLabel();
  const st = b.status || {};
  const kind = b.running ? '' : st.state === 'error' ? 'error' : st.state === 'ok' ? 'ok' : '';
  const text = b.running ? 'Backing up the printer setup…'
    : st.message ? st.message + (st.at ? ' (' + new Date(st.at).toLocaleString() + ')' : '')
    : b.settings ? 'Saved. The first backup runs tonight, or press "Back up now".' : 'There is nowhere to back up to: nothing is backed up off this server.';
  put($('backup-notice'), [h('div', {class: 'notice ' + kind, role: 'status'}, text)]);
  $('backup-run').disabled = !b.settings || b.running;
  $('backup-run').textContent = b.running ? 'Working…' : 'Back up now';
  $('backup-clear').hidden = !b.settings || !!backupFolder;
  if (!b.settings) $('backup-list').replaceChildren();
  else if (!backupListed) { backupListed = true; listBackups(); }
  if (b.running) waitForBackup();
}
async function listBackups() {
  const el = $('backup-list');
  el.replaceChildren(h('p', {class: 'small muted'}, 'Looking at the backups…'));
  try {
    const r = await api('/api/backup/list');
    if (!r.backups.length) { el.replaceChildren(h('p', {class: 'empty'}, 'No backups there yet.')); return; }
    el.replaceChildren(h('h2', null, backupFolder ? 'Backups in the backup folder' : 'Backups on the export'), table(['Backup', 'Size', ''], r.backups.map((b) => h('tr', null,
      h('td', {class: 'mono'}, b.name), h('td', {class: 'num'}, size(b.size_bytes)),
      h('td', null, h('a', {class: 'button', href: '/api/backup/download?name=' + encodeURIComponent(b.name), download: b.name + '.tar.gz',
        title: 'Download this backup, to restore it (see "Restoring a backup")'}, 'Download'))))));
  } catch (e) { el.replaceChildren(h('div', {class: 'notice error'}, e.message)); }
}
function size(n) {
  if (n == null) return '';
  return n < 1024 ? n + ' B' : n < 1048576 ? (n / 1024).toFixed(1) + ' KB' : (n / 1048576).toFixed(1) + ' MB';
}
let backupWaiting = null;
function waitForBackup() {
  if (backupWaiting) return;
  let tries = 0;
  backupWaiting = setInterval(async () => {
    tries += 1;
    try {
      const s = await fetch('/api/state').then((r) => (r.ok ? r.json() : null));
      if (!s) return;
      if (!s.backup.running || tries > 200) { clearInterval(backupWaiting); backupWaiting = null; backupListed = false; }
      renderBackup(s.backup);
    } catch (e) { /* try again */ }
  }, 3000);
}

// --- adding a printer -------------------------------------------------------
async function findPrinters(button) {
  $('add-panel').hidden = false;
  $('devices').replaceChildren(h('p', {class: 'muted'}, 'Looking for printers (about ten seconds)…'));
  button.disabled = true;
  try {
    const r = await api('/api/devices');
    const used = new Set((current ? current.printers : []).map((p) => p.uri));
    if (!r.devices.length) $('devices').replaceChildren(h('div', {class: 'card empty'}, 'None found. Check USB devices, or enter a network printer\'s address.'));
    else $('devices').replaceChildren(table(['Printer', ''], r.devices.map((d) => h('tr', null,
      h('td', null, h('strong', null, d.info), ' ', d.driverless && badge('driverless', 'ok'), used.has(d.uri) && badge('already added'), sub(d.uri)),
      h('td', null, h('button', {type: 'button', onclick: () => openForm(d)}, 'Add'))))));
  } catch (e) { $('devices').replaceChildren(h('div', {class: 'notice error'}, e.message)); }
  button.disabled = false;
}

function openForm(d) {
  $('add-form').hidden = false;
  $('add-uri').value = d ? d.uri : '';
  const label = d ? (d.model || d.info) : '';
  $('add-name').value = label.replace(/[^A-Za-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 40);
  $('add-description').value = label;
  $('driver-search').value = d && !d.driverless ? (d.model || '') : '';
  searchDrivers(!d || d.driverless || !d.model);
  $('add-form').scrollIntoView({behavior: 'smooth', block: 'nearest'});
  (d ? $('add-name') : $('add-uri')).focus();
}

let searchTimer = null;
async function searchDrivers(preferDriverless) {
  const sel = $('add-model');
  const base = [['everywhere', 'Driverless (IPP Everywhere / AirPrint): for network and modern USB printers'], ['raw', 'Raw: the computers that print bring their own driver']];
  let found = [];
  const q = $('driver-search').value.trim();
  if (q) { try { found = (await api('/api/drivers?q=' + encodeURIComponent(q))).drivers.map((x) => [x.name, x.label]); } catch (e) { say('error', e.message); } }
  const all = preferDriverless || !found.length ? base.concat(found) : found.concat(base);
  sel.replaceChildren(...all.map(([v, t]) => h('option', {value: v}, t)));
  sel.selectedIndex = 0;
}

// The address to paste in Ledger (Auto sort → Scan tab → the scanner's address), or any AirScan app.
function copyButton(text) {
  return h('button', {type: 'button', onclick: async (e) => {
    try { await navigator.clipboard.writeText(text); e.target.textContent = 'Copied'; }
    catch (err) { getSelection().selectAllChildren(e.target.previousSibling); e.target.textContent = 'Press Ctrl+C'; }
    setTimeout(() => { e.target.textContent = 'Copy'; }, 2000);
  }}, 'Copy');
}
function ledgerAddresses(list) {
  const line = (url) => h('div', {class: 'copy'}, h('span', {class: 'mono'}, url), copyButton(url));
  return [h('h2', null, 'Scanning into Ledger'),
    h('p', {class: 'small muted'}, 'In Ledger: Auto sort → Scan → enter the scanner\'s address (an admin), then scan from any device. "Find scanners" there finds these too when Ledger is on the same network.'),
    table(['Scanner', 'Address', 'On the tailnet'], list.map((s) => h('tr', null,
      h('td', null, h('strong', null, s.name)), h('td', null, line(s.url)), h('td', null, s.tailscale ? line(s.tailscale) : h('span', {class: 'muted'}, '–')))))];
}

// --- wiring -----------------------------------------------------------------
$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  say('login-error', '');
  try {
    const r = await api('/api/login', {password: $('login-password').value});
    $('login-password').value = '';
    if (r.must_change) showChoose(true); else await load();
  } catch (err) { say('login-error', err.message); }
});
$('choose-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  say('choose-error', '');
  if ($('pw-new').value !== $('pw-again').value) { say('choose-error', 'The two new passwords are not the same.'); return; }
  try {
    await api('/api/password', {current: $('pw-current').value, new: $('pw-new').value});
    for (const id of ['pw-current', 'pw-new', 'pw-again']) $(id).value = '';
    await load();
    say('notice', 'Password saved.');
  } catch (err) { say('choose-error', err.message); }
});
$('choose-cancel').addEventListener('click', () => { screen('app'); });
$('change-password').addEventListener('click', () => showChoose(false));
$('logout').addEventListener('click', async () => { try { await api('/api/logout', {}); } catch (e) { /* signed out either way */ } showLogin(); });
$('find-printers').addEventListener('click', (e) => findPrinters(e.target));
$('manual').addEventListener('click', () => openForm(null));
$('add-cancel').addEventListener('click', () => { $('add-form').hidden = true; });
$('driver-search').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => searchDrivers(false), 300); });
$('add-form').addEventListener('submit', (e) => {
  e.preventDefault();
  const name = $('add-name').value;
  act(e.submitter, async () => {
    await api('/api/printers', {name, uri: $('add-uri').value, model: $('add-model').value, description: $('add-description').value,
      location: $('add-location').value, shared: $('add-shared').checked});
    $('add-form').hidden = true; $('add-panel').hidden = true;
  }, 'Added ' + name + '.');
});
$('find-scanners').addEventListener('click', async (e) => {
  e.target.disabled = true;
  $('scanners').replaceChildren(h('p', {class: 'muted'}, 'Looking for scanners…'));
  try {
    const r = await api('/api/scanners');
    const out = [];
    if (r.ledger && r.ledger.length) out.push(...ledgerAddresses(r.ledger));
    if (r.scanners.length) out.push(h('h2', null, 'Scanners the server sees'), table(['Scanner', 'Kind', 'Device'], r.scanners.map((s) => h('tr', null,
      h('td', null, h('strong', null, (s.vendor + ' ' + s.model).trim())), h('td', null, badge(s.kind)), h('td', {class: 'mono small'}, s.device)))));
    if (r.driverless) out.push(h('h2', null, 'Driverless USB devices (shared directly)'), h('pre', {class: 'log'}, r.driverless));
    $('scanners').replaceChildren(...(out.length ? out : [h('div', {class: 'card empty'}, 'No scanner found. Check USB devices, then "Rescan devices".')]));
  } catch (err) { $('scanners').replaceChildren(h('div', {class: 'notice error'}, err.message)); }
  e.target.disabled = false;
});
$('raven-preview').addEventListener('click', (e) => ravenScan(e.target, '/api/raven/preview', {}, 'Test scan done: see it below.'));
$('rescan').addEventListener('click', (e) => act(e.target, () => api('/api/rescan', {}), 'Printing and scanning services restarted.'));
$('update-run').addEventListener('click', (e) => act(e.target, () => api('/api/update/run', {}),
  'Looking for a new release. If there is one it is installed, and this page reloads when it is done.'));
$('token-form').addEventListener('submit', (e) => {
  e.preventDefault();
  act(e.submitter, async () => { await api('/api/update/token', {token: $('github-token').value}); $('github-token').value = ''; },
    'Token saved. The updater checks for a new release with it.');
});
$('token-clear').addEventListener('click', (e) => act(e.target, () => api('/api/update/token', {clear: true}), 'Token removed.'));
$('update-auto').addEventListener('change', (e) => act(null, () => api('/api/update/auto', {on: e.target.checked}),
  e.target.checked ? 'New releases will be installed automatically, once a night.' : 'Automatic updates are off.'));
for (const id of Object.values(BACKUP_FIELDS)) $(id).addEventListener('input', backupLabel);
$('backup-form').addEventListener('submit', (e) => {
  e.preventDefault();
  act(e.submitter, async () => { await api('/api/backup/settings', backupForm()); backupListed = false; },
    'Backup settings saved. The printer setup is backed up every night and before each update.');
});
$('backup-test').addEventListener('click', async (e) => {
  e.target.disabled = true;
  put($('backup-notice'), [h('div', {class: 'notice', role: 'status'}, 'Testing…')]);
  try {
    const r = await api('/api/backup/test', backupForm());
    put($('backup-notice'), [h('div', {class: 'notice ' + (r.ok ? 'ok' : 'error'), role: 'status'}, r.message)]);
  } catch (err) { put($('backup-notice'), [h('div', {class: 'notice error', role: 'status'}, err.message)]); }
  e.target.disabled = false;
});
$('backup-run').addEventListener('click', (e) => act(e.target, () => api('/api/backup/run', {}), 'Backing up now.'));
$('backup-clear').addEventListener('click', (e) => {
  if (!confirm('Stop backing up to this export? The backups already on it stay.')) return;
  act(e.target, async () => { await api('/api/backup/clear', {}); backupFilled = false; }, 'Backups to the export are off.');
});

// First: are we signed in, and must the generated password be replaced?
(async () => {
  try {
    const me = await api('/api/me');
    if (me.must_change) showChoose(true); else await load();
  } catch (e) { if ($('choose').hidden) showLogin(); }
})();
