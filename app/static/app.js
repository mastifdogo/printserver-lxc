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
const tag = (text, kind) => h('span', {class: 'tag ' + (kind || '')}, text);

async function api(path, body) {
  const opts = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
  let res;
  try { res = await fetch(path, opts); } catch (e) { throw new Error('The server did not answer.'); }
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== '/api/login') { showLogin(); throw new Error('Log in again.'); }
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

function showLogin() { $('app').hidden = true; $('login').hidden = false; $('login-password').focus(); }

let current = null;

async function load() {
  const s = await api('/api/state');
  current = s;
  $('login').hidden = true; $('app').hidden = false;
  $('hostname').textContent = s.hostname;
  document.title = s.hostname + ' · print server';
  $('addresses').textContent = s.addresses.join('  ·  ');
  $('scan-link').href = 'http://' + location.hostname + ':8090/';
  renderPrinters(s.printers);
  renderUsb(s.usb);
  renderServices(s.services);
  renderTailscale(s.tailscale);
  renderUpdate(s.update);
  renderRaven(s.raven);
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
  const card = $('raven-card');
  card.hidden = !(r && (r.backend || r.connected));
  if (card.hidden) return;
  const when = (t) => new Date(t).toLocaleString();
  put($('raven-status'), [h('p', null,
    r.connected ? tag('connected', 'good') : tag('not connected', 'warn'),
    r.backend ? tag('driver ' + r.backend, 'good') : tag('no driver: install the latest update', 'bad'),
    r.flatfield ? tag('brightness calibrated', 'good') : tag('brightness not calibrated', 'warn'),
    r.fringe.length ? tag('fringes calibrated', 'good') : tag('fringes not calibrated', 'warn')),
    !r.connected && h('p', {class: 'hint'}, 'Switch the scanner\'s Wi-Fi off, connect it by USB, then press "Rescan devices" below.')]);
  const ready = r.connected && r.backend;
  $('raven-preview').disabled = !ready;

  const next = r.flat_next;
  put($('raven-flat'), [
    h('ul', {class: 'steps'}, r.flat_steps.map((s, i) => h('li', {class: r.flat_done.includes(s) ? 'done' : s === next ? 'next' : ''},
      (r.flat_done.includes(s) ? '✓ ' : (i + 1) + '. ') + FLAT_LABELS[s]))),
    h('p', null,
      h('button', {class: 'primary', disabled: !ready, onclick: (e) => ravenScan(e.target, '/api/raven/flatfield', {step: next},
        (res) => res.finished ? 'Brightness calibration saved. It applies to every scan from now on.' : 'Scan accepted. Feed the blank sheet again for the next step.')},
        'Feed the blank sheet, then press here (' + (r.flat_done.length + 1) + ' of ' + r.flat_steps.length + ')'), ' ',
      r.flat_done.length ? h('button', {onclick: (e) => act(e.target, () => api('/api/raven/flatfield/restart', {}))}, 'Start over') : null, ' ',
      r.flatfield ? h('button', {class: 'danger', onclick: (e) => { if (confirm('Remove the brightness calibration?')) act(e.target, () => api('/api/raven/reset', {what: 'flatfield'}), 'Brightness calibration removed.'); }}, 'Remove calibration') : null),
    r.flatfield && h('p', {class: 'hint'}, 'Calibrated ' + when(r.flatfield) + '. Calibrate again whenever colours drift.')]);

  const have = new Map(r.fringe.map((f) => [f.dpi, f]));
  put($('raven-fringe'), [
    h('p', null, r.fringe_dpis.map((dpi) => [h('button', {disabled: !ready, onclick: (e) => ravenScan(e.target, '/api/raven/fringe', {dpi}, 'Fringe correction for ' + dpi + ' dpi saved.')},
      'Feed the text page, then scan at ' + dpi + ' dpi' + (have.has(dpi) ? ' ✓' : '')), ' ']),
      r.fringe.length ? h('button', {class: 'danger', onclick: (e) => { if (confirm('Remove the fringe calibration?')) act(e.target, () => api('/api/raven/reset', {what: 'fringe'}), 'Fringe calibration removed.'); }}, 'Remove calibration') : null),
    r.fringe.length ? h('p', {class: 'hint'}, 'Saved: ' + r.fringe.map((f) => f.dpi + ' dpi (red ' + f.red.toFixed(2) + ', blue ' + f.blue.toFixed(2) + ' lines)').join(' · ')) : null]);

  const img = $('raven-image');
  img.hidden = !r.preview;
  if (r.preview) img.src = '/api/raven/preview.png?t=' + encodeURIComponent(r.preview);
}

function renderPrinters(list) {
  const box = $('printers');
  if (!list.length) { box.replaceChildren(h('p', {class: 'hint'}, 'No printers yet. "Add a printer" lists the ones this server can see.')); return; }
  box.replaceChildren(...list.map((p) => {
    const post = (action, done) => (e) => act(e.target, () => api('/api/printers/' + encodeURIComponent(p.name) + '/' + action, {}), done);
    const state = p.state === 'paused' ? tag('paused', 'warn') : p.state === 'printing' ? tag('printing', 'good') : tag('ready', 'good');
    return h('div', {class: 'item'},
      h('div', {class: 'what'},
        h('strong', null, p.description || p.name), state,
        p.default && tag('default'), p.shared ? tag('shared') : tag('not shared', 'warn'),
        p.jobs ? tag(p.jobs + (p.jobs === 1 ? ' job' : ' jobs') + ' waiting') : null,
        h('small', null, p.name + (p.location ? ' · ' + p.location : '') + (p.model ? ' · ' + p.model : '')),
        h('small', null, p.uri),
        p.detail && h('small', null, p.detail)),
      h('div', {class: 'actions'},
        h('button', {onclick: post('test', 'Test page sent to ' + p.name + '.')}, 'Test page'),
        p.state === 'paused' ? h('button', {onclick: post('resume')}, 'Resume') : h('button', {onclick: post('pause')}, 'Pause'),
        h('button', {onclick: post(p.shared ? 'unshare' : 'share')}, p.shared ? 'Stop sharing' : 'Share'),
        !p.default && h('button', {onclick: post('default')}, 'Make default'),
        p.jobs ? h('button', {onclick: post('cancel')}, 'Cancel jobs') : null,
        h('button', {class: 'danger', onclick: (e) => { if (confirm('Remove the printer "' + p.name + '"?')) post('delete', 'Removed ' + p.name + '.')(e); }}, 'Remove')));
  }));
}

function renderUsb(usb) {
  const box = $('usb');
  if (!usb.passed_in) {
    box.replaceChildren(h('p', {class: 'error'}, 'No USB devices are passed into this container. On the Proxmox host run pve-printserver-setup.sh <ctid>, then restart the container.'));
  } else if (!usb.devices.length) {
    box.replaceChildren(h('p', {class: 'hint'}, 'Nothing is plugged in (or the host passes nothing through).'));
  } else {
    box.replaceChildren(...usb.devices.map((d) => h('div', {class: 'item'},
      h('div', {class: 'what'}, h('strong', null, d.label), d.usable ? tag('usable', 'good') : tag('not usable', 'bad'),
        h('small', null, 'ID ' + d.id + (d.usable ? '' : ' · the host has not opened this device to the container: on the host run  sh pve-printserver-setup.sh <ctid> ' + d.vendor + '  and replug it')))))); 
  }
}

function renderServices(list) {
  $('services').replaceChildren(...list.map((s) => h('div', {class: 'item'},
    h('div', {class: 'what'}, h('strong', null, s.unit), tag(s.state, s.state === 'active' ? 'good' : s.state === 'inactive' ? 'warn' : 'bad')),
    h('div', {class: 'actions'},
      h('button', {onclick: async (e) => {
        e.target.disabled = true;
        try { const r = await api('/api/logs?unit=' + encodeURIComponent(s.unit)); $('logs').textContent = r.text || 'No log lines.'; $('logs').hidden = false; }
        catch (err) { say('error', err.message); }
        e.target.disabled = false;
      }}, 'Log'),
      h('button', {onclick: (e) => act(e.target, () => api('/api/services/' + s.unit + '/restart', {}), 'Restarted ' + s.unit + '.')}, 'Restart')))));
}

function renderTailscale(t) {
  const box = $('tailscale');
  if (t.state === 'no-device') box.replaceChildren(h('p', {class: 'hint'}, 'Not available: the Proxmox host has not passed /dev/net/tun into this container (pve-printserver-setup.sh does that).'));
  else if (t.state === 'Running') box.replaceChildren(h('p', null, 'Connected as ', h('strong', null, t.name || '?'), ' · ' + t.addresses.join(' · ')),
    h('p', {class: 'hint'}, 'From your tailnet: this page at https://' + (t.name || '<name>') + '/ , printers at ipp://' + (t.name || '<name>') + ':631/printers/<printer name>'));
  else box.replaceChildren(h('p', null, 'Not connected. In the container run ', h('code', null, 'tailscale up'), ' and open the link it prints.'));
}

function renderUpdate(u) {
  const lines = [h('p', null, 'Installed: ', h('strong', null, u.installed || 'unknown'),
    u.latest && u.latest !== u.installed ? [' · latest: ', h('strong', null, u.latest)] : null,
    u.running ? tag('installing…', 'warn') : u.state === 'available' ? tag('update available', 'warn') : u.state === 'current' ? tag('up to date', 'good') : u.state === 'error' ? tag('check failed', 'bad') : null)];
  if (u.message) lines.push(h('p', {class: u.state === 'error' ? 'error' : 'hint'}, u.message));
  if (u.checked_at) lines.push(h('p', {class: 'hint'}, 'Last checked ' + new Date(u.checked_at).toLocaleString()));
  $('update').replaceChildren(...lines);
  $('update-install').hidden = u.state !== 'available' || u.running;
}

// --- adding a printer -------------------------------------------------------
async function findPrinters(button) {
  $('add-panel').hidden = false;
  $('devices').replaceChildren(h('p', {class: 'hint'}, 'Looking for printers (about ten seconds)…'));
  button.disabled = true;
  try {
    const r = await api('/api/devices');
    const used = new Set((current ? current.printers : []).map((p) => p.uri));
    if (!r.devices.length) $('devices').replaceChildren(h('p', {class: 'hint'}, 'None found. Check "USB devices" below, or enter a network printer\'s address.'));
    else $('devices').replaceChildren(...r.devices.map((d) => h('div', {class: 'item'},
      h('div', {class: 'what'}, h('strong', null, d.info), d.driverless && tag('driverless'), used.has(d.uri) && tag('already added'), h('small', null, d.uri)),
      h('div', {class: 'actions'}, h('button', {onclick: () => openForm(d)}, 'Add')))));
  } catch (e) { $('devices').replaceChildren(h('p', {class: 'error'}, e.message)); }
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

// --- wiring -----------------------------------------------------------------
$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('login-error').textContent = '';
  try { await api('/api/login', {password: $('login-password').value}); $('login-password').value = ''; await load(); }
  catch (err) { $('login-error').textContent = err.message; }
});
$('logout').addEventListener('click', async () => { try { await api('/api/logout', {}); } catch (e) { /* logged out either way */ } showLogin(); });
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
// The address to paste in Ledger (Auto sort → Scan tab → the scanner's address), or any AirScan app.
function copyButton(text) {
  return h('button', {onclick: async (e) => {
    try { await navigator.clipboard.writeText(text); e.target.textContent = 'Copied'; }
    catch (err) { getSelection().selectAllChildren(e.target.previousSibling); e.target.textContent = 'Press Ctrl+C'; }
    setTimeout(() => { e.target.textContent = 'Copy'; }, 2000);
  }}, 'Copy');
}
function ledgerAddresses(list) {
  const line = (label, url) => h('div', {class: 'actions'}, h('small', null, label), h('code', null, url), copyButton(url));
  return h('div', {class: 'ledger'},
    h('h3', null, 'Scanning into Ledger'),
    h('p', {class: 'hint'}, 'In Ledger: Auto sort → Scan → enter the scanner\'s address (an admin), then scan from any device. "Find scanners" there finds these too when Ledger is on the same network.'),
    list.map((s) => h('div', {class: 'item'}, h('div', {class: 'what'}, h('strong', null, s.name),
      line('Address', s.url), s.tailscale ? line('On the tailnet', s.tailscale) : null))));
}
$('find-scanners').addEventListener('click', async (e) => {
  e.target.disabled = true;
  $('scanners').replaceChildren(h('p', {class: 'hint'}, 'Looking for scanners…'));
  try {
    const r = await api('/api/scanners');
    const rows = r.scanners.map((s) => h('div', {class: 'item'}, h('div', {class: 'what'}, h('strong', null, (s.vendor + ' ' + s.model).trim()), tag(s.kind), h('small', null, s.device))));
    if (r.ledger && r.ledger.length) rows.unshift(ledgerAddresses(r.ledger), ...(r.scanners.length ? [h('h3', null, 'Scanners the server sees')] : []));
    if (r.driverless) rows.push(h('h3', null, 'Driverless USB devices (shared directly)'), h('pre', null, r.driverless));
    $('scanners').replaceChildren(...(rows.length ? rows : [h('p', {class: 'hint'}, 'No scanner found. Check "USB devices" below, then "Rescan devices".')]));
  } catch (err) { $('scanners').replaceChildren(h('p', {class: 'error'}, err.message)); }
  e.target.disabled = false;
});
$('raven-preview').addEventListener('click', (e) => ravenScan(e.target, '/api/raven/preview', {}, 'Test scan done: see it below.'));
$('rescan').addEventListener('click', (e) => act(e.target, () => api('/api/rescan', {}), 'Printing and scanning services restarted.'));
$('update-check').addEventListener('click', (e) => act(e.target, () => api('/api/update/check', {})));
$('update-install').addEventListener('click', (e) => {
  if (!confirm('Install the update now? The admin page restarts; printing continues.')) return;
  act(e.target, async () => { await api('/api/update/install', {}); waitForUpdate(); }, 'Installing the update. This page reloads when it is done.');
});
function waitForUpdate() {
  const was = current && current.update.installed;
  let tries = 0;
  const t = setInterval(async () => {
    tries += 1;
    try {
      const s = await api('/api/state');
      if ((s.update.installed !== was && !s.update.running) || s.update.state === 'error' || tries > 60) { clearInterval(t); location.reload(); }
    } catch (e) { if (e.message === 'Log in again.' || tries > 60) { clearInterval(t); location.reload(); } }
  }, 3000);
}
$('password-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  say('error', '');
  try {
    await api('/api/password', {current: $('pw-current').value, new: $('pw-new').value});
    $('pw-current').value = ''; $('pw-new').value = '';
    showLogin(); $('login-error').textContent = 'Password changed. Log in with the new one.';
  } catch (err) { say('error', err.message); }
});

load().catch(() => showLogin());
