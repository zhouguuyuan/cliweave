'use strict';

const state = {
  key: '',
  connectionGeneration: 0,
  connected: false,
  accounts: [],
  routes: [],
  usage: [],
  overview: null,
  capabilities: null,
  plugins: [],
  pluginGeneration: 0,
  activeTab: 'overview',
  accountFilters: { search: '', provider: 'all', status: 'all' },
  usageFilters: { search: '', outcome: 'all' },
  selectedAccounts: new Set(),
  nodeRequestGeneration: 0,
  editingAccountId: null,
  pendingConfirm: null,
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const hasValue = value => value !== null && value !== undefined && value !== '';
const isNumber = value => typeof value === 'number' && Number.isFinite(value);

function makeElement(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined && text !== null) element.textContent = String(text);
  if (className) element.className = className;
  return element;
}

function appendText(parent, tag, text, className) {
  const child = makeElement(tag, text, className);
  parent.append(child);
  return child;
}

function setText(selector, text) {
  const element = $(selector);
  if (element) element.textContent = text === undefined || text === null ? '' : String(text);
}

function displayValue(value, unknown = 'Unknown') {
  return hasValue(value) ? String(value) : unknown;
}

function numberValue(value, unknown = 'Unknown') {
  return isNumber(value) ? value.toLocaleString('en-US') : unknown;
}

function providerName(provider) {
  return ({ claude: 'Claude Code', codex: 'Codex', agy: 'agy' })[provider] || displayValue(provider);
}

function statusMessage(message, isError = false) {
  const status = $('#status');
  if (status) {
    status.textContent = message;
    status.dataset.level = isError ? 'error' : 'success';
  }
}

function setConnection(connected) {
  state.connected = connected;
  document.body.classList.toggle('connected', connected);
  $('#disconnect').hidden = !connected;
  $('#global-refresh').disabled = !connected;
  setText('#connection-label', connected ? 'Connected' : 'Disconnected');
  $('#connection-state').classList.toggle('is-connected', connected);
  const topDot = $('#connection-state .connection-dot');
  if (topDot) topDot.classList.toggle('is-connected', connected);
}

function setBusy(button, busy) {
  if (!button) return;
  button.disabled = busy;
  if (busy) button.setAttribute('aria-busy', 'true');
  else button.removeAttribute('aria-busy');
}

async function run(task, button) {
  setBusy(button, true);
  try {
    await task();
  } catch (error) {
    const message = error instanceof Error ? error.message : 'Operation failed.';
    const field = button?.closest('dialog[open]')?.querySelector('.form-error');
    if (field) field.textContent = message;
    else statusMessage(message, true);
  } finally {
    setBusy(button, false);
  }
}

async function api(path, method = 'GET', body) {
  if (!state.key) throw new Error('Enter the CliWeave management key first.');
  const generation = state.connectionGeneration;
  const headers = { Authorization: `Bearer ${state.key}` };
  const options = { method, headers, cache: 'no-store' };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(`/v0/management${path}`, options);
  } catch {
    throw new Error('Cannot reach the local control plane. Check that the service is running.');
  }
  if (generation !== state.connectionGeneration || !state.key) throw new Error('The connection changed. The previous request\'s result was discarded.');
  if (response.status === 401) clearLocalState();
  const contentType = response.headers.get('content-type') || '';
  const payload = contentType.includes('json') ? await response.json() : null;
  if (response.ok && generation !== state.connectionGeneration) throw new Error('The connection changed. The previous request\'s result was discarded.');
  if (!response.ok) {
    const message = payload && payload.error && payload.error.message;
    throw new Error(message || `Request failed: ${response.status}`);
  }
  return payload || {};
}

function epochDate(epoch) {
  if (!isNumber(epoch)) return 'Unknown time';
  const milliseconds = epoch < 100000000000 ? epoch * 1000 : epoch;
  const date = new Date(milliseconds);
  if (Number.isNaN(date.getTime())) return 'Unknown time';
  return new Intl.DateTimeFormat('en-US', { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

function relativeUpdated(epoch) {
  if (!isNumber(epoch)) return 'Unknown time';
  return epochDate(epoch);
}

function clampPercent(value) {
  return Math.max(0, Math.min(100, value));
}

function quotaFromResponse(payload) {
  if (!payload || typeof payload !== 'object') return null;
  if (Object.prototype.hasOwnProperty.call(payload, 'quota')) return payload.quota;
  if (payload.data && typeof payload.data === 'object' && Object.prototype.hasOwnProperty.call(payload.data, 'quota')) return payload.data.quota;
  if (payload.status && Array.isArray(payload.windows)) return payload;
  return null;
}

function authenticationLabel(account) {
  if (account.authentication === 'authenticated') return ['Authenticated', 'status-good'];
  if (account.authentication === 'error') return ['Authentication error', 'status-error'];
  return ['Authentication unknown', 'status-warn'];
}

function quotaSummary(quota) {
  if (!quota || quota.status !== 'known') {
    if (!quota) return ['Quota unknown', 'status-warn'];
    if (quota.status === 'unsupported') return ['Quota lookup unsupported', 'status-warn'];
    if (quota.status === 'error') return ['Quota lookup error', 'status-error'];
    return ['Quota unknown', 'status-warn'];
  }
  if (quota.refresh_error) return ['Quota refresh failed; previous observation retained', 'status-warn'];
  if (quota.stale) return ['Quota observation expired', 'status-warn'];
  if (quota.ordinary_usage_allowed === false) return ['Provider quota restricted', 'status-error'];
  return ['Quota loaded', 'status-good'];
}

function createPill(text, className = '') {
  return makeElement('span', text, `status-pill ${className}`.trim());
}

function createProviderPill(provider) {
  return makeElement('span', providerName(provider), 'provider-pill');
}

function createTag(text) {
  return makeElement('span', text, 'tag');
}

function createActionButton(label, action, id, danger = false) {
  const button = makeElement('button', label, `button ${danger ? 'button-danger' : 'button-quiet'}`);
  button.type = 'button';
  button.dataset.action = action;
  if (id !== undefined) button.dataset.id = id;
  return button;
}

function statusForAccount(account) {
  if (!account.enabled) return ['Disabled', 'status-warn'];
  if (isNumber(account.cooldown_until) && account.cooldown_until > Date.now() / 1000) return ['Local cooldown', 'status-warn'];
  if (account.quota && account.quota.ordinary_usage_allowed === false) return ['Provider quota restricted', 'status-error'];
  if (account.authentication === 'error' || hasValue(account.last_error_code)) return ['Error', 'status-error'];
  if (account.authentication === 'authenticated') return ['Enabled', 'status-good'];
  return ['Unknown status', 'status-warn'];
}

function renderQuota(quota) {
  const wrapper = makeElement('div', undefined, 'quota-block');
  const heading = makeElement('div', undefined, 'quota-heading');
  const [summary, summaryClass] = quotaSummary(quota);
  heading.append(makeElement('strong', 'Quota windows'), createPill(summary, summaryClass));
  wrapper.append(heading);
  if (!quota || quota.status !== 'known' || !Array.isArray(quota.windows) || !quota.windows.length) {
    const unknown = makeElement('div', undefined, `quota-unknown ${quota && quota.status === 'error' ? 'quota-error' : ''}`.trim());
    const title = quota && quota.status === 'unsupported' ? 'Provider does not support read-only quota queries' : quota && quota.status === 'error' ? 'Quota query returned an error' : 'Quota unknown';
    appendText(unknown, 'strong', title);
    const reason = quota && (quota.message || quota.error || quota.refresh_error);
    appendText(unknown, 'span', reason || 'No quota query has run, or the server returned no usable windows.');
    wrapper.append(unknown);
    return wrapper;
  }
  quota.windows.forEach(window => {
    const row = makeElement('div', undefined, 'quota-window');
    const rowHead = makeElement('div', undefined, 'quota-window-head');
    appendText(rowHead, 'span', displayValue(window.name || window.id));
    const hasRemaining = isNumber(window.remaining_percent);
    const hasUsed = isNumber(window.used_percent);
    const amount = hasRemaining ? clampPercent(window.remaining_percent) : hasUsed ? clampPercent(window.used_percent) : null;
    const amountText = hasRemaining ? `Remaining ${window.remaining_percent}%` : hasUsed ? `Used ${window.used_percent}%` : 'Value unknown';
    appendText(rowHead, 'span', amountText);
    row.append(rowHead);
    if (amount !== null) {
      const progress = document.createElement('progress');
      progress.max = 100;
      progress.value = amount;
      progress.setAttribute('aria-label', `${displayValue(window.name || window.id)}: ${amountText}`);
      row.append(progress);
    } else {
      const unknown = makeElement('div', 'No percentage was returned for this window.', 'quota-unknown');
      row.append(unknown);
    }
    const resetText = isNumber(window.resets_at) ? `Reset time: ${epochDate(window.resets_at)}` : 'Reset time: unknown';
    const scopeText = hasValue(window.scope) ? ` · Scope: ${window.scope}` : '';
    appendText(row, 'div', resetText + scopeText, 'quota-reset');
    wrapper.append(row);
  });
  if (quota.stale) appendText(wrapper, 'div', `Cached observation: ${epochDate(quota.checked_at)}`, 'quota-reset');
  return wrapper;
}

function renderAccountCard(account) {
  const card = makeElement('article', undefined, 'account-card');
  const [accountStatus, accountStatusClass] = statusForAccount(account);
  if (accountStatusClass === 'status-error') card.classList.add('card-error');
  const head = makeElement('div', undefined, 'account-card-head');
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.className = 'account-select';
  checkbox.checked = state.selectedAccounts.has(account.id);
  checkbox.dataset.accountSelect = account.id;
  checkbox.setAttribute('aria-label', `Select account ${account.id}`);
  head.append(checkbox);
  const heading = makeElement('div', undefined, 'account-heading');
  appendText(heading, 'h3', hasValue(account.label) ? account.label : account.id);
  appendText(heading, 'span', account.id, 'account-id');
  head.append(heading);
  const actions = makeElement('div', undefined, 'account-actions');
  actions.append(
    createActionButton('Refresh quota', 'refresh-quota', account.id),
    createActionButton('Check authentication', 'check-account', account.id),
    createActionButton('Edit', 'edit-account', account.id),
    createActionButton('Clear state', 'reset-state', account.id),
  );
  if (account.provider === 'codex') actions.append(createActionButton('Use official reset', 'reset-quota', account.id));
  actions.append(
    createActionButton(account.pending_login ? 'View sign-in' : canSignIn(account) ? 'Sign in with ChatGPT' : 'Native sign-in command', 'login-account', account.id),
    createActionButton('Add route', 'profile-route', account.id),
  );
  head.append(actions);
  card.append(head);

  const meta = makeElement('div', undefined, 'account-meta');
  meta.append(createProviderPill(account.provider), createPill(accountStatus, accountStatusClass));
  const [authText, authClass] = authenticationLabel(account);
  meta.append(createPill(authText, authClass));
  if (account.quota) {
    const [quotaText, quotaClass] = quotaSummary(account.quota);
    meta.append(createPill(quotaText, quotaClass));
  }
  if (Array.isArray(account.tags)) account.tags.forEach(tag => meta.append(createTag(tag)));
  card.append(meta);

  const details = makeElement('div', undefined, 'account-details');
  const detailList = makeElement('dl', undefined, 'detail-list');
  const detailEntries = [
    ['Proxy node', hasValue(account.node_name) ? account.node_name : 'Inherit environment'],
    ['Native directory', hasValue(account.directory) ? account.directory : 'Current native default directory'],
    ['Priority / Weight', `${displayValue(account.priority)} / ${displayValue(account.weight)}`],
    ['Check authentication', isNumber(account.auth_checked) ? epochDate(account.auth_checked) : 'Not checked'],
    ['Local cooldown', isNumber(account.cooldown_until) && account.cooldown_until > Date.now() / 1000 ? `Until ${epochDate(account.cooldown_until)}` : 'No active cooldown'],
    ['Generation history', isNumber(account.last_success_at) ? `Succeeded at ${epochDate(account.last_success_at)}` : 'No successful generation recorded'],
  ];
  if (account.egress_mode === 'random') detailEntries.splice(1, 0, ['Proxy rotation', 'Random node per new session']);
  if (hasValue(account.last_error_code)) detailEntries.push(['Latest error', `${account.last_error_code}${isNumber(account.last_error_at) ? ` · ${epochDate(account.last_error_at)}` : ''}`]);
  detailEntries.forEach(([term, value]) => {
    const line = document.createElement('div');
    appendText(line, 'dt', term);
    appendText(line, 'dd', value);
    detailList.append(line);
  });
  details.append(detailList, renderQuota(account.quota));
  card.append(details);
  return card;
}

function filteredAccounts() {
  const { search, provider, status } = state.accountFilters;
  const needle = search.trim().toLocaleLowerCase();
  return state.accounts.filter(account => {
    const haystack = [account.id, account.label, account.directory, ...(Array.isArray(account.tags) ? account.tags : [])].filter(hasValue).join(' ').toLocaleLowerCase();
    if (needle && !haystack.includes(needle)) return false;
    if (provider !== 'all' && account.provider !== provider) return false;
    if (status === 'enabled' && account.enabled !== true) return false;
    if (status === 'disabled' && account.enabled !== false) return false;
    if (status === 'error' && !(account.authentication === 'error' || hasValue(account.last_error_code))) return false;
    if (status === 'unknown' && !(account.authentication === 'unknown' || !hasValue(account.authentication))) return false;
    return true;
  });
}

function renderAccounts() {
  const host = $('#account-list');
  if (!host) return;
  host.replaceChildren();
  const accounts = filteredAccounts();
  if (!accounts.length) {
    const empty = makeElement('div', undefined, 'empty-state');
    appendText(empty, 'span', state.accounts.length ? 'No matching accounts' : '◎', 'empty-mark');
    appendText(empty, 'strong', state.accounts.length ? 'No results match these filters' : 'No accounts registered');
    appendText(empty, 'p', state.accounts.length ? 'Clear filters to view all accounts.' : 'Add an account here or run cliweave account add in a terminal.');
    host.append(empty);
  } else {
    accounts.forEach(account => host.append(renderAccountCard(account)));
  }
  const count = state.selectedAccounts.size;
  setText('#selected-account-count', count);
  const bulkBar = $('#bulk-bar');
  if (bulkBar) bulkBar.hidden = count === 0;
}

function syncRouteAccountOptions(selected = '') {
  const select = $('#route-account');
  if (!select) return;
  select.replaceChildren();
  if (!state.accounts.length) {
    const option = makeElement('option', 'Register an account first');
    option.value = '';
    select.append(option);
    return;
  }
  state.accounts.forEach(account => {
    const option = makeElement('option', `${account.id} · ${providerName(account.provider)}`);
    option.value = account.id;
    option.disabled = account.enabled === false;
    select.append(option);
  });
  if (state.accounts.some(account => account.id === selected && account.enabled !== false)) select.value = selected;
}

function renderRoutes() {
  const host = $('#route-list');
  if (!host) return;
  host.replaceChildren();
  if (!state.routes.length) {
    const empty = makeElement('div', undefined, 'empty-state');
    appendText(empty, 'span', '↗', 'empty-mark');
    appendText(empty, 'strong', 'No model routes configured');
    appendText(empty, 'p', 'Add a route to make a stable model alias available to frontends.');
    host.append(empty);
    return;
  }
  state.routes.forEach(route => {
    const card = makeElement('article', undefined, 'route-card');
    const alias = makeElement('div');
    appendText(alias, 'div', route.alias, 'route-alias');
    alias.append(createPill(route.enabled ? 'Enabled' : 'Disabled', route.enabled ? 'status-good' : 'status-warn'));
    const account = state.accounts.find(item => item.id === route.account_id);
    const accountText = makeElement('div', `${displayValue(route.account_id)}${account ? ` · ${providerName(account.provider)}` : ''}`, 'route-account');
    const model = makeElement('div', displayValue(route.model), 'route-model');
    const actions = makeElement('div', undefined, 'route-actions');
    actions.append(createActionButton('Remove', 'remove-route', route.alias, true));
    actions.firstChild.dataset.accountId = route.account_id || '';
    card.append(alias, accountText, model, actions);
    host.append(card);
  });
}

function outcomeLabel(outcome) {
  return hasValue(outcome) ? String(outcome) : 'Unknown outcome';
}

function filteredUsage() {
  const { search, outcome, endpoint } = state.usageFilters;
  const needle = search.trim().toLocaleLowerCase();
  return state.usage.filter(item => {
    if (endpoint && displayValue(item[endpoint.key]) !== endpoint.label) return false;
    const haystack = `${displayValue(item.account_id)} ${displayValue(item.alias)}`.toLocaleLowerCase();
    return (!needle || haystack.includes(needle)) && (outcome === 'all' || outcomeLabel(item.outcome) === outcome);
  });
}

// Row counts are aggregated on the server, so one row can represent many turns.
function drawTurns(host, rows, by) {
  host.replaceChildren();
  const groups = new Map();
  for (const row of rows) {
    if (!isNumber(row.count) || row.count <= 0) continue;
    const label = displayValue(row[by]);
    groups.set(label, (groups.get(label) || 0) + row.count);
  }
  const sorted = [...groups].sort((a, b) => b[1] - a[1]);
  if (!sorted.length) {
    appendText(host, 'p', 'No recorded turns to compare.', 'empty-state');
    return;
  }
  for (const [label, count] of sorted.slice(0, 5)) {
    const line = makeElement('div', undefined, 'turn-row');
    appendText(line, 'span', label).title = label;
    const bar = makeElement('progress');
    bar.max = sorted[0][1];
    bar.value = count;
    bar.setAttribute('aria-hidden', 'true');
    line.append(bar);
    appendText(line, 'strong', numberValue(count));
    host.append(line);
  }
  if (sorted.length > 5) appendText(host, 'small', 'Top 5 of ' + numberValue(sorted.length), 'summary-meta');
}

// Keep both ends on one scale. Merge small groups only after counting all turns.
function drawFlow(host, usage) {
  host.replaceChildren();
  const rows = usage.filter(row => isNumber(row.count) && row.count > 0);
  const total = rows.reduce((sum, row) => sum + row.count, 0);
  if (!total) {
    appendText(host, 'p', 'No recorded turns to compare.', 'empty-state');
    return;
  }

  const height = 260;
  const palette = ['#547794', '#69978f', '#8b859f', '#af957c', '#8299ad', '#969a9d'];
  function endpoints(key) {
    const counts = new Map();
    for (const row of rows) {
      const name = displayValue(row[key]);
      counts.set(name, (counts.get(name) || 0) + row.count);
    }
    const sorted = [...counts].sort((a, b) => b[1] - a[1]);
    const nodes = sorted.slice(0, 5).map(([label, count]) => ({ key, label, count }));
    if (sorted.length > 5) {
      const count = sorted.slice(5).reduce((sum, pair) => sum + pair[1], 0);
      nodes.push({ label: 'Other (' + (sorted.length - 5) + ')', count });
    }
    const lookup = new Map(nodes.filter(node => node.key).map(node => [node.label, node]));
    return { nodes, find: row => lookup.get(displayValue(row[key])) || nodes.at(-1) };
  }
  const left = endpoints('alias');
  const right = endpoints('account_id');
  const scale = (height - 32 * Math.max(left.nodes.length, right.nodes.length)) / total;
  const links = new Map(left.nodes.map(node => [node, new Map()]));
  for (const row of rows) {
    const destinations = links.get(left.find(row));
    const target = right.find(row);
    destinations.set(target, (destinations.get(target) || 0) + row.count);
  }

  const graph = makeElement('div', undefined, 'flow-graph');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 500 ' + height);
  svg.setAttribute('preserveAspectRatio', 'none');
  svg.setAttribute('aria-hidden', 'true');
  const paths = [];
  function labels(side, title, tag) {
    const column = makeElement('div', undefined, 'flow-labels');
    appendText(column, 'span', title, 'eyebrow');
    const gap = (height - total * scale) / side.nodes.length;
    let y = gap / 2;
    for (const node of side.nodes) {
      const size = node.count * scale;
      node.offset = y;
      const entry = makeElement(node.key ? 'button' : 'div', undefined, 'flow-node');
      entry.style.top = ((y + size / 2) / height * 100) + '%';
      appendText(entry, 'span', node.label);
      appendText(entry, tag, numberValue(node.count));
      entry.title = node.label + ' · ' + numberValue(node.count) + ' turns';
      if (node.key) {
        entry.type = 'button';
        entry.addEventListener('click', () => {
          state.usageFilters = { search: '', outcome: 'all', endpoint: node };
          $('#usage-search').value = '';
          $('#usage-outcome-filter').value = 'all';
          $('#group-usage').value = node.key === 'alias' ? 'account_id' : 'alias';
          switchTab('usage');
          renderUsage();
          $('#clear-endpoint').focus();
        });
        const highlight = active => {
          for (const {path, from, to} of paths) {
            path.classList.toggle('dim', active && node !== from && node !== to);
          }
        };
        for (const event of ['mouseenter', 'focus']) entry.addEventListener(event, () => highlight(true));
        for (const event of ['mouseleave', 'blur']) entry.addEventListener(event, () => highlight(false));
      }
      column.append(entry);
      y += size + gap;
    }
    return column;
  }
  graph.append(labels(left, 'Model alias', 'strong'), svg, labels(right, 'Account', 'b'));
  // Stack ribbons independently at each end, in the order of the opposite column.
  left.nodes.forEach((from, index) => {
    for (const to of right.nodes) {
      const count = links.get(from).get(to);
      if (!count) continue;
      const thickness = count * scale;
      const a = from.offset + thickness / 2;
      const b = to.offset + thickness / 2;
      const path = document.createElementNS(svg.namespaceURI, 'path');
      path.setAttribute('d', 'M0 ' + a + ' C230 ' + a + ' 270 ' + b + ' 500 ' + b);
      path.setAttribute('stroke-width', thickness);
      path.setAttribute('stroke', palette[index]);
      const title = document.createElementNS(svg.namespaceURI, 'title');
      title.textContent = from.label + ' → ' + to.label + ' · ' + numberValue(count) + ' turns';
      path.append(title);
      svg.append(path);
      paths.push({path, from, to});
      from.offset += thickness;
      to.offset += thickness;
    }
  });
  host.append(graph);
  const details = makeElement('details', undefined, 'flow-details');
  appendText(details, 'summary', 'Show flow counts');
  for (const {path} of paths) appendText(details, 'div', path.textContent);
  host.append(details);
}


function reportedTokens(count, known) {
  return !known && count === 0 ? 'Unknown' : numberValue(count);
}

function drawCoverage() {
  const host = $('#coverage');
  host.replaceChildren();
  if (!state.overview) return;
  const turns = state.usage.reduce((sum, row) => sum + row.count, 0);
  const known = state.usage.reduce((sum, row) => sum + row.known_usage_count, 0);
  if (!Number.isFinite(turns) || !Number.isFinite(known) || turns <= 0 || known < 0 || known > turns) {
    appendText(host, 'p', 'No usage coverage available.', 'empty-state');
    return;
  }
  const dial = makeElement('div', undefined, 'coverage-dial');
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 100 100');
  svg.setAttribute('aria-hidden', 'true');
  const ring = document.createElementNS(ns, 'circle');
  for (const [key, value] of Object.entries({cx:50, cy:50, r:43, pathLength:100})) ring.setAttribute(key, value);
  svg.append(ring.cloneNode());
  ring.setAttribute('stroke-dasharray', (100 * known / turns) + ' 100');
  svg.append(ring);
  dial.append(svg);
  const percent = 100 * known / turns;
  const label = percent > 99 && known < turns ? '>99%' : percent < 1 && known ? '<1%' : Math.round(percent) + '%';
  appendText(dial, 'strong', label);
  const list = makeElement('dl');
  // Use the same usage snapshot for the ring and its legend.
  const tokens = key => reportedTokens(state.usage.reduce((sum, row) =>
    isNumber(row[key]) ? sum + row[key] : NaN, 0), known);
  for (const [title, value] of [['Known usage', numberValue(known)], ['Unknown usage', numberValue(turns - known)],
      ['Reported input tokens', tokens('input_tokens')], ['Reported output tokens', tokens('output_tokens')]]) {
    appendText(list, 'dt', title);
    appendText(list, 'dd', value);
  }
  host.append(dial, list);
}

function renderUsage() {
  const host = $('#usage-list');
  if (!host) return;
  host.replaceChildren();
  const { endpoint } = state.usageFilters;
  const clear = $('#clear-endpoint');
  clear.hidden = !endpoint;
  clear.textContent = endpoint ? (endpoint.key === 'alias' ? 'Model alias' : 'Account') + ' · ' + endpoint.label + ' ×' : '';
  const rows = filteredUsage();
  $('.usage-chart').hidden = !rows.length;
  drawTurns($('#filtered-chart'), rows, $('#group-usage').value);
  if (!rows.length) {
    const empty = makeElement('div', undefined, 'empty-state');
    appendText(empty, 'span', '▤', 'empty-mark');
    appendText(empty, 'strong', state.usage.length ? 'No results match these filters' : 'No usage recorded');
    appendText(empty, 'p', state.usage.length ? 'Clear filters to view all usage.' : 'Usage aggregates appear after the server records calls.');
    host.append(empty);
    return;
  }
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['Account / alias', 'Outcome', 'Turns', 'Input tokens', 'Output tokens', 'Known usage', 'Last updated'].forEach(label => headRow.append(makeElement('th', label)));
  head.append(headRow);
  table.append(head);
  const body = document.createElement('tbody');
  rows.forEach(item => {
    const row = document.createElement('tr');
    const identity = document.createElement('td');
    appendText(identity, 'strong', `${displayValue(item.account_id)} / ${displayValue(item.alias)}`);
    const outcome = makeElement('td', outcomeLabel(item.outcome));
    const count = makeElement('td', numberValue(item.count), 'numeric');
    const input = makeElement('td', reportedTokens(item.input_tokens, item.known_usage_count), 'numeric');
    const output = makeElement('td', reportedTokens(item.output_tokens, item.known_usage_count), 'numeric');
    const known = makeElement('td', `${numberValue(item.known_usage_count)} / ${numberValue(item.count)}`, 'numeric');
    const updated = makeElement('td', relativeUpdated(item.updated));
    row.append(identity, outcome, count, input, output, known, updated);
    body.append(row);
  });
  table.append(body);
  host.append(table);
}

function metricCard(label, value, detail) {
  const card = makeElement('article', undefined, 'metric-card');
  appendText(card, 'span', label, 'eyebrow');
  appendText(card, 'strong', displayValue(value), 'metric-value');
  appendText(card, 'span', detail, 'metric-label');
  return card;
}

function renderOverview() {
  const grid = $('#overview-grid');
  if (!grid) return;
  grid.replaceChildren();
  drawCoverage();
  drawFlow($('#turns-chart'), state.usage);
  if (state.overview) {
    const o = state.overview;
    grid.append(
      metricCard('Accounts', numberValue(o.accounts), numberValue(o.enabled_accounts) + ' enabled'),
      metricCard('Models', numberValue(o.models), 'Enabled aliases'),
      metricCard('Sessions', numberValue(o.active_sessions), 'Currently active'),
      metricCard('Completed', numberValue(o.completed_rounds), numberValue(o.failed_rounds) + ' failed turns'),
    );
  }
  const summary = $('#overview-account-summary');
  summary.replaceChildren();
  if (!state.accounts.length) {
    appendText(summary, 'p', state.connected ? 'The server returned no registered accounts.' : 'Connect to view account status.', 'empty-state');
  } else {
    state.accounts.slice(0, 8).forEach(account => {
      const row = makeElement('div', undefined, 'summary-row');
      const name = makeElement('div', undefined, 'summary-name');
      appendText(name, 'strong', hasValue(account.label) ? account.label : account.id);
      appendText(name, 'span', providerName(account.provider), 'summary-meta');
      const [label, className] = statusForAccount(account);
      row.append(name, createPill(label, className));
      summary.append(row);
    });
  }
  renderCapabilities('#capabilities-summary');
  renderCapabilities('#integration-capabilities');
}

function capabilityEntries() {
  const value = state.capabilities;
  if (!value || typeof value !== 'object') return [];
  const entries = [];
  if (hasValue(value.description)) entries.push(['Description', value.description]);
  ['protocols', 'backends', 'features', 'plugins'].forEach(key => {
    if (Array.isArray(value[key])) entries.push([key, value[key].map(item => typeof item === 'object' ? JSON.stringify(item) : String(item)).join(', ')]);
  });
  ['supports_websocket', 'supports_multimodal', 'independent_deployment'].forEach(key => {
    if (typeof value[key] === 'boolean') entries.push([key, value[key] ? 'true' : 'false']);
  });
  return entries;
}

function renderCapabilities(selector) {
  const host = $(selector);
  if (!host) return;
  host.replaceChildren();
  const entries = capabilityEntries();
  if (!entries.length) {
    appendText(host, 'p', state.connected ? 'The server returned no capabilities to display.' : 'Connect to read protocol and backend details.', 'empty-state');
    return;
  }
  entries.forEach(([label, value]) => {
    const item = makeElement('div', undefined, 'capability-item');
    const content = makeElement('span');
    appendText(content, 'strong', `${label}: `);
    content.append(document.createTextNode(value));
    item.append(content);
    host.append(item);
  });
}

function renderIntegration() {
  const origin = window.location.origin;
  setText('#instance-origin', origin);
  setText('#messages-url', `${origin}/v1/messages`);
  setText('#responses-url', `${origin}/v1/responses`);
  setText('#chat-url', `${origin}/v1/chat/completions`);
  $('#api-base').value = `${origin}/v1`;
  const select = $('#api-alias');
  const previous = select.value;
  const enabled = new Set(state.accounts.filter(a => a.enabled).map(a => a.id));
  const aliases = new Set(state.routes.filter(r => r.enabled && enabled.has(r.account_id)).map(r => r.alias));
  select.replaceChildren(...Array.from(aliases, alias => new Option(alias, alias)));
  if (aliases.has(previous)) select.value = previous;
  renderExample();
}

function renderExample() {
  const model = $('#api-alias').value;
  $('#copy-api-example').disabled = !model;
  const payload = JSON.stringify({model, input: 'Reply only OK'});
  setText('#api-example', model ? `curl -sS '${$('#api-base').value}/responses' \\\n  -H "Authorization: Bearer $CLIWEAVE_KEY" \\\n  -H 'Content-Type: application/json' \\\n  -d '${payload}'` : 'Connect and add an enabled model route first.');
}

async function loadPlugins() {
  const generation = ++state.pluginGeneration;
  $('#plugin-import').disabled = !state.connected;
  if (!state.connected) return renderPlugins();
  const result = await api('/plugins');
  if (generation !== state.pluginGeneration) return;
  state.plugins = result.data;
  renderPlugins();
}

async function changePlugin(path, method, body, message) {
  await api(path, method, body);
  statusMessage(message);
  await loadPlugins();
}

async function importPlugin(file) {
  if (!file) return;
  if (file.size > 16384) throw new Error('Choose a JSON plugin file up to 16 KiB.');
  const generation = state.connectionGeneration;
  const manifest = JSON.parse(await file.text());
  if (generation !== state.connectionGeneration) return;
  if (!manifest?.id) throw new Error('Select a plugin manifest with an id.');
  openConfirm({ title: 'Import local plugin?', label: 'Import',
    message: `${manifest.id} from ${file.name}`,
    warning: 'A newer version replaces a disabled local copy. Review the installed rule before enabling it.',
    action: async () => {
      $('#plugin-filter').value = 'installed';
      $('#plugin-search').value = '';
      await changePlugin('/plugins', 'POST', { manifest }, 'Imported. Review the rule before enabling it.');
    },
  });
}

const PLUGIN_LABELS = {
  request: 'Request rule',
  usage: 'Usage report',
  network: 'Egress nodes',
  onboarding: 'Login machine',
  'account-policy': 'Account policy',
};

const CAPABILITY_WARNINGS = {
  network: 'Account egress node selection, random pool rotation, and the node management API become active. Existing bindings keep using their node even after disabling or uninstalling this plugin.',
  onboarding: 'CliWeave will read only status from the local GPT login machine over loopback. Credentials are never proxied through CliWeave.',
  'account-policy': 'Scheduled policy runs can consume official provider reset credits when the weekly window is below 50%, and flag unconfirmed sign-ins for review. No accounts are removed.',
};

function networkPluginEnabled() {
  return state.plugins.some(item => item.installed && item.enabled && item.manifest?.hook === 'network');
}

function policyActionText(entry) {
  let text = `${displayValue(entry.account_id)} · ${displayValue(entry.feature)}: ${displayValue(entry.action)}`;
  if (hasValue(entry.outcome)) text += ` (${entry.outcome})`;
  if (entry.refresh_failed) text += ' · quota refresh failed';
  if (hasValue(entry.error)) text += ` · ${entry.error}`;
  return text;
}

function renderPolicyResult(row, report, ran) {
  row.querySelector('.plugin-result')?.remove();
  const box = appendText(row, 'div', null, 'plugin-result');
  box.setAttribute('role', 'status');
  if (!ran || !report || typeof report !== 'object') {
    appendText(box, 'strong', 'No policy report yet.');
    appendText(box, 'p', 'Run policy to check assigned accounts. Viewing this report never redeems reset credits.');
    return;
  }
  const actionsList = Array.isArray(report.actions) ? report.actions : [];
  appendText(box, 'strong', `Last checked ${epochDate(report.checked_at)} · ${numberValue(report.accounts)} assigned accounts · ${actionsList.length} policy events.`);
  if (actionsList.length) {
    const lines = appendText(box, 'ol');
    actionsList.forEach(entry => appendText(lines, 'li', policyActionText(entry)));
  }
}

async function showPluginDeployments(row, path) {
  row.querySelector('.plugin-deployments')?.remove();
  const { data, features } = await api(`${path}/deployments`);
  const box = appendText(row, 'div', null, 'plugin-deployments');
  const candidates = state.accounts.filter(account => account.provider === 'codex');
  if (!candidates.length) {
    appendText(box, 'p', 'Register a Codex account before assigning policy features.', 'empty-state');
    return;
  }
  const assigned = new Map((Array.isArray(data) ? data : []).map(item => [item.account_id, new Set(item.features)]));
  candidates.forEach(account => {
    const line = appendText(box, 'div', null, 'plugin-deployment-row');
    appendText(line, 'strong', account.id);
    const selected = assigned.get(account.id) || new Set();
    (Array.isArray(features) ? features : []).forEach(feature => {
      const label = makeElement('label');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.value = feature;
      input.checked = selected.has(feature);
      label.append(input, document.createTextNode(feature === 'auto_reset' ? ' Reset below 50%' : ' Review sign-in'));
      line.append(label);
      const hint = feature === 'auto_reset'
        ? 'Use an official reset credit when the weekly window is below 50%.'
        : 'Flag unconfirmed sign-ins for review without removing the account.';
      label.title = hint;
    });
    const save = appendText(line, 'button', 'Save', 'button button-quiet');
    save.type = 'button';
    save.addEventListener('click', () => run(async () => {
      const chosen = Array.from(line.querySelectorAll('input:checked')).map(input => input.value);
      if (chosen.length) await api(`${path}/deployments`, 'POST', { account_id: account.id, features: chosen });
      else await api(`${path}/deployments/${encodeURIComponent(account.id)}`, 'DELETE');
      statusMessage(`${account.id}: policy deployment saved (${chosen.join(', ') || 'none'}).`);
    }, save));
  });
}

function renderPlugins() {
  const list = $('#plugin-list');
  list.replaceChildren();
  if (!state.connected) {
    appendText(list, 'p', 'Connect with the management key to browse and manage plugins.', 'empty-state');
    return;
  }
  const query = $('#plugin-search').value.trim().toLowerCase();
  const filter = $('#plugin-filter').value;
  for (const { manifest, source, installed, enabled, update } of state.plugins) {
    const { id, name, description, author, license, hook, version } = manifest;
    if (filter === 'installed' ? !installed : filter !== 'all' && filter !== hook) continue;
    if (!JSON.stringify(manifest).toLowerCase().includes(query)) continue;
    const path = `/plugins/${encodeURIComponent(id)}`;
    const row = appendText(list, 'article', null, 'plugin-row');
    row.dataset.plugin = id;
    const info = appendText(row, 'div');
    const title = appendText(info, 'div', null, 'plugin-title');
    appendText(title, 'h3', name);
    title.append(createTag(PLUGIN_LABELS[hook] || 'Plugin'));
    if (installed) title.append(createPill(enabled ? 'Enabled' : 'Disabled', enabled ? 'status-good' : ''));
    appendText(info, 'p', description);
    appendText(info, 'p', `${source === 'local' ? 'Local file' : 'Bundled'} · ${author} · v${version} · ${license}`, 'plugin-byline');
    const details = appendText(info, 'details');
    appendText(details, 'summary', 'View source');
    appendText(details, 'pre', JSON.stringify(manifest, null, 2), 'code-block');
    if (update) {
      appendText(details, 'p', `Version ${update.version} available. Disable before updating.`);
      appendText(details, 'pre', JSON.stringify(update, null, 2), 'code-block');
    }
    const actions = appendText(row, 'div', null, 'plugin-actions');
    function action(label, callback, style = 'quiet') {
      const button = appendText(actions, 'button', label, `button button-${style}`);
      button.type = 'button';
      button.addEventListener('click', () => run(callback, button));
    }
    if (!installed || update) {
      if (enabled) appendText(actions, 'span', `Disable to update to ${update.version}`);
      else action(installed ? `Update to ${update.version}` : 'Install', () =>
        changePlugin('/plugins', 'POST', { id }, 'Installed. Review the plugin before enabling it.'), 'secondary');
    }
    if (!installed) continue;
    if (hook === 'usage' && enabled) {
      action('Run report', async () => {
        const { total, data } = await api(`${path}/run`, 'POST');
        row.querySelector('.plugin-result')?.remove();
        const result = appendText(row, 'div', null, 'plugin-result');
        result.setAttribute('role', 'status');
        appendText(result, 'strong', total ? `Showing ${data.length} of ${total} matching groups` : 'No matching usage records.');
        if (total) {
          const rows = appendText(result, 'ol');
          data.forEach(r => appendText(rows, 'li', `${r.alias} via ${r.account_id}: ${r.outcome} × ${numberValue(r.count)}`));
        }
      }, 'primary');
    }
    if (hook in CAPABILITY_WARNINGS && enabled) {
      const runLabel = hook === 'account-policy' ? 'Run policy' : hook === 'onboarding' ? 'Machine status' : 'Check nodes';
      action(runLabel, async () => {
        const result = await api(`${path}/run`, 'POST');
        if (hook === 'account-policy') {
          renderPolicyResult(row, result, true);
          return;
        }
        row.querySelector('.plugin-result')?.remove();
        const box = appendText(row, 'div', null, 'plugin-result');
        box.setAttribute('role', 'status');
        if (hook === 'onboarding') {
          appendText(box, 'strong', result.available ? `Login machine reachable at ${result.url}; running: ${result.running}` : `Login machine unreachable at ${result.url || 'localhost'}.`);
        } else {
          appendText(box, 'strong', `${numberValue(result.nodes)} egress nodes stored.`);
        }
      }, 'primary');
      if (hook === 'account-policy') {
        action('View report', async () => {
          const result = await api(`${path}/report`);
          renderPolicyResult(row, result.report, result.ran);
        });
        action('Assign accounts', () => showPluginDeployments(row, path));
      }
    }
    const toggle = () => changePlugin(path, 'PATCH', { version, enabled: !enabled }, enabled ? 'Plugin disabled.' : 'Plugin enabled.');
    action(enabled ? 'Disable' : 'Enable', () => {
      if (enabled || hook === 'usage') return toggle();
      if (hook in CAPABILITY_WARNINGS) {
        openConfirm({ title: `Enable ${PLUGIN_LABELS[hook].toLowerCase()} plugin?`, message: `${name} (${id})`,
          warning: CAPABILITY_WARNINGS[hook], label: 'Enable', action: toggle });
        return;
      }
      openConfirm({ title: 'Enable request rule?', message: `${name} (${id})`,
        warning: `New sessions matching all of these conditions will be rejected on every API: ${JSON.stringify(manifest.when)}`,
        label: 'Enable', action: toggle });
    }, enabled ? 'quiet' : 'primary');
    action('Uninstall', () => openConfirm({ title: 'Uninstall plugin?', message: `${name} (${id})`,
      warning: hook in CAPABILITY_WARNINGS
        ? 'This removes the installed capability plugin. Account settings, routes, usage records and native credentials are kept, but the capability stops applying immediately.'
        : 'This removes the installed rule. Accounts, routes and usage records are kept.',
      label: 'Uninstall',
      action: () => changePlugin(path, 'DELETE', undefined, 'Plugin uninstalled.'),
    }), 'danger');
  }
  if (!list.children.length) appendText(list, 'p', 'No matches. Try another search or choose All plugins.', 'empty-state');
}

function renderAll() {
  renderOverview();
  renderAccounts();
  syncRouteAccountOptions($('#route-account') ? $('#route-account').value : '');
  renderRoutes();
  renderUsage();
  renderIntegration();
  if (state.activeTab === 'system') void loadSystem();
  if (state.activeTab === 'plugins') void run(loadPlugins);
}

function updateOutcomeOptions() {
  const select = $('#usage-outcome-filter');
  if (!select) return;
  const current = state.usageFilters.outcome;
  const outcomes = Array.from(new Set(state.usage.map(item => outcomeLabel(item.outcome))));
  select.replaceChildren(makeElement('option', 'All outcomes'));
  select.firstChild.value = 'all';
  outcomes.forEach(outcome => {
    const option = makeElement('option', outcome);
    option.value = outcome;
    select.append(option);
  });
  select.value = outcomes.includes(current) ? current : 'all';
  state.usageFilters.outcome = select.value;
}

async function loadData() {
  if (!state.key) throw new Error('Enter the CliWeave management key first.');
  const [overview, accounts, routes, usage, capabilities, plugins] = await Promise.all([
    api('/overview'),
    api('/accounts'),
    api('/routes'),
    api('/usage'),
    api('/capabilities'),
    api('/plugins'),
  ]);
  state.overview = overview;
  state.accounts = Array.isArray(accounts.data) ? accounts.data : [];
  state.routes = Array.isArray(routes.data) ? routes.data : [];
  state.usage = Array.isArray(usage.data) ? usage.data : [];
  state.capabilities = capabilities;
  state.plugins = Array.isArray(plugins.data) ? plugins.data : [];
  const validIds = new Set(state.accounts.map(account => account.id));
  state.selectedAccounts = new Set(Array.from(state.selectedAccounts).filter(id => validIds.has(id)));
  updateOutcomeOptions();
  setConnection(true);
  renderAll();
  setText('#last-updated', `Updated just now · ${new Intl.DateTimeFormat('en-US', { timeStyle: 'short' }).format(new Date())}`);
}

function clearLocalState() {
  clearSignIn();
  closeModal('signin-modal');
  closeModal('account-modal');
  $('#account-node-id').replaceChildren();
  state.connectionGeneration += 1;
  state.key = '';
  state.connected = false;
  state.accounts = [];
  state.routes = [];
  state.usage = [];
  state.usageFilters = { search: '', outcome: 'all' };
  $('#usage-search').value = '';
  $('#usage-outcome-filter').value = 'all';
  state.overview = null;
  state.capabilities = null;
  state.plugins = [];
  state.pendingConfirm = null;
  closeModal('confirm-modal');
  $('#plugin-search').value = '';
  $('#plugin-filter').value = 'all';
  $('#plugin-list').replaceChildren();
  $('#plugin-import').disabled = true;
  state.selectedAccounts.clear();
  $('#management-key').value = '';
  setConnection(false);
  setText('#last-updated', 'Not loaded');
  renderAll();
}

function openModal(id) {
  const modal = $(`#${id}`);
  if (!modal) return;
  if (typeof modal.showModal === 'function') modal.showModal();
  else modal.setAttribute('open', '');
}

function closeModal(id) {
  const modal = $(`#${id}`);
  if (!modal) return;
  if (typeof modal.close === 'function') modal.close();
  else modal.removeAttribute('open');
}

function canSignIn(account) {
  return account.managed_codex && account.authentication !== 'authenticated' && !state.routes.some(r => r.account_id === account.id);
}

let signIn = null;

function clearSignIn() {
  clearTimeout(signIn?.timer);
  signIn = null;
  $('#signin-link').removeAttribute('href');
  $('#signin-link').hidden = $('#signin-cancel').hidden = $('#signin-route').hidden = true;
  setText('#signin-error', '');
  setText('#signin-policy', '');
  $('#signin-policy').hidden = true;
  setText('#signin-state', '');
}

function showSignIn(account) {
  clearSignIn();
  $('#signin-form').hidden = Boolean(account);
  $('#signin-progress').hidden = !account;
  $('#signin-id').value = '';
  openModal('signin-modal');
  if (account) void beginSignIn(account.id, false, account.pending_login);
  else $('#signin-id').focus();
}

async function beginSignIn(id, create, pending) {
  const flow = {id, path: `/accounts/${encodeURIComponent(id)}/login`};
  signIn = flow;
  $('#signin-start').disabled = true;
  setText('#signin-error', '');
  try {
    if (create) {
      await api('/accounts', 'POST', {id, provider: 'codex', isolated: true});
      await loadData();
      if (signIn !== flow) return;
    }
    $('#signin-form').hidden = true;
    $('#signin-progress').hidden = false;
    setText('#signin-account', id);
    setText('#signin-state', 'Waiting for the official Codex client…');
    if (pending) {
      flow.path += `/${pending}`;
    } else {
      const started = await api(flow.path, 'POST', {});
      flow.path += `/${started.id}`;
      if (signIn !== flow) {
        await api(flow.path, 'DELETE');
        return;
      }
      $('#signin-link').href = started.authorization_url;
      $('#signin-link').hidden = false;
    }
    $('#signin-cancel').hidden = false;
    setText('#signin-state', pending ? 'Finish in the open OpenAI tab, or cancel to start again.' : 'Open the official page on this computer. Return here after approval. The session expires in five minutes.');
    await pollSignIn(flow);
  } catch (err) {
    if (signIn !== flow) return;
    setText('#signin-state', 'Sign-in not completed. The profile was not removed.');
    setText('#signin-error', err.message);
  } finally {
    $('#signin-start').disabled = false;
  }
}

async function pollSignIn(flow) {
  try {
    const result = await api(flow.path);
    if (signIn !== flow || flow.cancelling) return;
    if (result.phase === 'waiting') {
      flow.timer = setTimeout(() => pollSignIn(flow), 1800);
      return;
    }
    $('#signin-link').removeAttribute('href');
    $('#signin-link').hidden = $('#signin-cancel').hidden = true;
    if (result.phase !== 'authenticated') {
      const labels = {
        waiting: 'Waiting for the official Codex client…',
        cancelled: 'Sign-in cancelled. The profile was not removed.',
        expired: result.error || 'Sign-in timed out; start again explicitly. No automatic retry.',
        failed: result.error || 'Sign-in failed. The profile was not removed.',
      };
      setText('#signin-state', result.error || labels[result.phase] || `Sign-in ${result.phase}.`);
      await loadData();
      return;
    }
    const policy = result.policy_deployment;
    if (policy) {
      const policyElement = $('#signin-policy');
      policyElement.hidden = false;
      if (policy.status === 'deployed') {
        policyElement.textContent = `Weekly guard deployed: ${(policy.features || []).join(', ')}.`;
        policyElement.dataset.level = 'success';
      } else if (policy.status === 'plugin_disabled') {
        policyElement.textContent = 'Weekly guard not deployed: no account-policy plugin is enabled.';
        policyElement.dataset.level = 'warn';
      } else {
        policyElement.textContent = `Weekly guard deployment failed (${policy.error || 'error'}); sign-in remains authenticated.`;
        policyElement.dataset.level = 'error';
      }
    }
    setText('#signin-state', 'Approval received. Checking this profile…');
    const base = `/accounts/${encodeURIComponent(flow.id)}`;
    const checked = await api(`${base}/check`, 'POST');
    if (checked.status !== 'authenticated') throw new Error('Codex did not confirm this profile. Check authentication again.');
    await api(`${base}/quota`, 'POST');
    await loadData();
    if (signIn !== flow) return;
    const account = state.accounts.find(a => a.id === flow.id);
    setText('#signin-state', `Authenticated. ${quotaSummary(account?.quota)[0]}. Choose a model to make it available over the API.`);
    $('#signin-route').hidden = !account?.enabled;
  } catch (err) {
    if (signIn === flow) {
      setText('#signin-state', 'Could not confirm the latest status. Refresh Accounts and check authentication.');
      setText('#signin-error', err.message);
    }
  }
}

async function cancelSignIn() {
  const flow = signIn;
  if (!flow) return;
  flow.cancelling = true;
  clearTimeout(flow.timer);
  try {
    const result = await api(flow.path, 'DELETE');
    if (signIn !== flow) return;
    closeModal('signin-modal');
    await loadData();
    statusMessage(`Sign-in ${result.phase}. The profile is still registered.`);
  } catch (err) {
    if (signIn === flow) setText('#signin-error', err.message);
  }
}

function fillAccountForm(account) {
  const form = $('#account-form');
  const nodeGeneration = ++state.nodeRequestGeneration;
  state.editingAccountId = account ? account.id : null;
  form.reset();
  $('#account-modal-title').textContent = account ? 'Edit account' : 'Add account';
  $('#account-modal-description').textContent = account ? 'Account ID, client, and native directory are immutable. Proxy and scheduling changes apply to new sessions only.' : 'Register a reference to a native directory without reading or copying its tokens.';
  $('#account-submit').textContent = account ? 'Save changes' : 'Register account';
  $('#edit-only-fields').hidden = !account;
  $('#account-id').disabled = Boolean(account);
  $('#account-provider').disabled = Boolean(account);
  $('#account-directory').disabled = true;
  $('#account-isolated').disabled = Boolean(account);
  $('#account-id').value = account ? account.id : '';
  $('#account-provider').value = account ? account.provider : 'claude';
  $('#account-directory').value = account && hasValue(account.directory) ? account.directory : '';
  $('#account-isolated').checked = !account;
  $('#account-label').value = account && hasValue(account.label) ? account.label : '';
  $('#account-tags').value = account && Array.isArray(account.tags) ? account.tags.join(', ') : '';
  $('#account-priority').value = account && isNumber(account.priority) ? account.priority : '';
  $('#account-weight').value = account && isNumber(account.weight) ? account.weight : '';
  $('#account-enabled').checked = account ? account.enabled !== false : true;
  const select = $('#account-node-id');
  select.replaceChildren(new Option('Inherit environment', ''));
  if (account?.node_id) select.add(new Option(account.node_name, account.node_id, false, true));
  $('#account-egress-mode').value = account?.egress_mode === 'random' ? 'random' : 'sticky';
  $('#account-node-url').value = '';
  $('#account-node-hint').textContent = '';
  $('#account-form-error').textContent = '';
  const showNodes = networkPluginEnabled();
  const nodeField = $('#account-node-field');
  const nodeTools = $('#account-node-tools');
  const modeField = $('#account-egress-mode-field');
  if (nodeField) nodeField.hidden = !showNodes;
  if (nodeTools) nodeTools.hidden = !showNodes;
  if (modeField) modeField.hidden = !showNodes;
  openModal('account-modal');
  (account ? (showNodes ? select : $('#account-label')) : $('#account-id')).focus();
  if (showNodes) loadAccountNodes(nodeGeneration);
}

async function loadAccountNodes(generation) {
  try {
    const {data} = await api('/nodes');
    if (generation !== state.nodeRequestGeneration || !$('#account-modal').open) return;
    updateNodeChoices(data);
  } catch (err) {
    if (generation === state.nodeRequestGeneration && $('#account-modal').open) {
      $('#account-form-error').textContent = `Could not load proxy nodes. Existing selection is unchanged. ${err.message}`;
    }
  }
}

function updateNodeChoices(nodes) {
  const select = $('#account-node-id');
  const selected = select.value;
  const options = new Map([...select.options].map(option => [option.value, option]));
  for (const node of nodes) {
    if (!options.has(node.id)) options.set(node.id, new Option(node.name, node.id));
  }
  const labels = new Map();
  for (const option of options.values()) {
    const label = option.dataset.name ?? option.text;
    option.dataset.name = label;
    if (!labels.has(label)) labels.set(label, []);
    labels.get(label).push(option);
  }
  for (const [name, group] of labels) {
    for (const option of group) {
      option.text = group.length > 1 && option.value ? `${name} · ${option.value.slice(0, 6)}` : name;
    }
  }
  select.replaceChildren(...options.values());
  select.value = selected;
}

async function importAccountNodes() {
  const generation = state.nodeRequestGeneration;
  const input = $('#account-node-url');
  const url = input.value.trim();
  input.value = '';
  if (!/^https:\/\//i.test(url)) throw new Error('Enter an HTTPS Clash subscription URL.');
  const {data} = await api('/nodes', 'POST', {url});
  if (generation !== state.nodeRequestGeneration || !$('#account-modal').open) return;
  updateNodeChoices(data);
  $('#account-form-error').textContent = '';
  $('#account-node-hint').textContent = `Imported ${data.length} nodes. Choose a node above, then save the account.`;
  $('#account-node-id').focus();
}

async function deleteSelectedAccountNode() {
  const generation = state.nodeRequestGeneration;
  const select = $('#account-node-id');
  const option = select.selectedOptions[0];
  if (!option?.value) throw new Error('Select an unused proxy node to delete.');
  if (!window.confirm(`Delete “${option.text}” from the local node list?`)) return;
  await api(`/nodes/${encodeURIComponent(option.value)}`, 'DELETE');
  if (generation !== state.nodeRequestGeneration || !$('#account-modal').open) return;
  state.nodeRequestGeneration += 1;
  if (select.value === option.value) select.value = '';
  option.remove();
  $('#account-form-error').textContent = '';
  $('#account-node-hint').textContent = 'Node deleted.';
}

function accountPatchFromForm(form) {
  const data = new FormData(form);
  const patch = {};
  const label = String(data.get('label') || '').trim();
  const tags = String(data.get('tags') || '').split(',').map(tag => tag.trim()).filter(Boolean);
  const priority = Number(data.get('priority'));
  const weight = Number(data.get('weight'));
  if (label) patch.label = label;
  else patch.label = '';
  patch.tags = tags;
  if (Number.isInteger(priority) && priority >= -100 && priority <= 100) patch.priority = priority;
  if (Number.isInteger(weight) && weight >= 1 && weight <= 100) patch.weight = weight;
  patch.enabled = data.get('enabled') === 'on';
  return patch;
}

async function submitAccountForm(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const error = $('#account-form-error');
  error.textContent = '';
  const data = new FormData(form);
  const showNodes = networkPluginEnabled();
  if (showNodes && ($('#account-node-url').value.trim() || $('#account-node-import').disabled)) {
    error.textContent = 'Finish importing the subscription and select a node, or clear the URL before saving.';
    return;
  }
  const submit = $('#account-submit');
  await run(async () => {
    if (state.editingAccountId) {
      const account = state.accounts.find(item => item.id === state.editingAccountId);
      const patch = accountPatchFromForm(form);
      if (showNodes) {
        const selectedNodeId = $('#account-node-id').value || null;
        if (String(account?.node_id ?? '') !== String(selectedNodeId ?? '')) patch.node_id = selectedNodeId;
        const selectedMode = $('#account-egress-mode').value === 'random' ? 'random' : 'sticky';
        if (String(account?.egress_mode || 'sticky') !== selectedMode) patch.egress_mode = selectedMode;
      }
      await api(`/accounts/${encodeURIComponent(state.editingAccountId)}`, 'PATCH', patch);
      closeModal('account-modal');
      await loadData();
      statusMessage('Local account scheduling settings saved.');
      return;
    }
    const id = String(data.get('id') || '').trim();
    const provider = String(data.get('provider') || '');
    const directory = String(data.get('directory') || '').trim();
    const isolated = data.get('isolated') === 'on';
    const body = { id, provider };
    if (showNodes) {
      body.node_id = $('#account-node-id').value || null;
      body.egress_mode = $('#account-egress-mode').value === 'random' ? 'random' : 'sticky';
    }
    if (directory) body.directory = directory;
    else if (isolated) body.isolated = true;
    await api('/accounts', 'POST', body);
    const patch = accountPatchFromForm(form);
    if (patch.label || patch.tags.length || patch.priority !== undefined || patch.weight !== undefined || patch.enabled === false) {
      try {
        await api(`/accounts/${encodeURIComponent(id)}`, 'PATCH', patch);
      } catch (failure) {
        closeModal('account-modal');
        if (state.connected) await loadData();
        statusMessage(`Account ${id} was registered, but saving preferences failed. Edit the existing account instead of registering it again. ${failure.message}`, 'error');
        return;
      }
    }
    closeModal('account-modal');
    await loadData();
    statusMessage('Account registered. Native sign-in and inference remain unverified.');
  }, submit);
  if (!state.connected) error.textContent = 'Operation failed. Check the management key and service status.';
}

function openRouteForm(id = '') {
  if (id && !state.accounts.some(a => a.id === id && a.enabled)) {
    statusMessage('Enable the selected account before adding a route.', true);
    return;
  }
  $('#route-form').reset();
  $('#route-form-error').textContent = '';
  $('#native-models').replaceChildren();
  syncRouteAccountOptions(id);
  $('#route-enabled').checked = true;
  openModal('route-modal');
  $('#route-alias').focus();
  if (id) $('#discover-models').click();
}

async function discoverModels(button) {
  const accountId = $('#route-account').value;
  if (!accountId) throw new Error('Register and select an account first.');
  const payload = await api(`/accounts/${encodeURIComponent(accountId)}/models`);
  if ($('#route-account').value !== accountId || !$('#route-modal').open) return;
  const models = Array.isArray(payload.data) ? payload.data : [];
  const list = $('#native-models');
  list.replaceChildren();
  models.forEach(model => {
    if (!model || !hasValue(model.id)) return;
    const option = makeElement('option');
    option.value = model.id;
    list.append(option);
  });
  const defaultModel = models.find(model => model && model.default === true) || models[0];
  if (defaultModel && hasValue(defaultModel.id)) {
    $('#route-model').value = defaultModel.id;
    suggestAlias();
  } else $('#route-form-error').textContent = 'No models returned. Check sign-in and the native CLI.';
  statusMessage(models.length ? `Read ${models.length} native model catalog entries. This does not verify quota or successful generation.` : 'The native catalog returned no models.');
}

function suggestAlias() {
  const alias = $('#route-alias');
  if (alias.value && alias.value !== alias.dataset.suggestion) return;
  const model = $('#route-model').value.trim();
  alias.value = model ? `${$('#route-account').value}/${model}` : '';
  alias.dataset.suggestion = alias.value;
}

async function submitRouteForm(event) {
  event.preventDefault();
  const error = $('#route-form-error');
  error.textContent = '';
  const body = {
    alias: $('#route-alias').value.trim(),
    account_id: $('#route-account').value,
    model: $('#route-model').value.trim(),
    enabled: $('#route-enabled').checked,
  };
  if (state.routes.some(r => r.alias === body.alias && r.account_id !== body.account_id) &&
      !window.confirm('This alias is shared. New requests may go to different accounts. Use a unique alias for account-specific routing. Share it?')) return;
  await run(async () => {
    await api('/routes', 'POST', body);
    closeModal('route-modal');
    await loadData();
    if (body.enabled) {
      $('#api-alias').value = body.alias;
      renderExample();
      switchTab('integrate');
    }
    statusMessage('Model route saved.');
  }, event.submitter);
}

function openConfirm({ title, message, warning, label = 'Confirm', action }) {
  state.pendingConfirm = action;
  setText('#confirm-modal-title', title);
  setText('#confirm-message', message);
  const warningElement = $('#confirm-warning');
  warningElement.textContent = warning || '';
  warningElement.hidden = !warning;
  setText('#confirm-submit', label);
  openModal('confirm-modal');
  $('#confirm-submit').focus();
}

async function submitConfirm(event) {
  event.preventDefault();
  const action = state.pendingConfirm;
  state.pendingConfirm = null;
  closeModal('confirm-modal');
  if (action) await run(action, event.submitter);
}

function selectedIds() {
  return Array.from(state.selectedAccounts);
}

async function refreshQuotaForAccount(id) {
  const account = state.accounts.find(item => item.id === id);
  if (!account) throw new Error('The account is no longer in the current list.');
  const payload = await api(`/accounts/${encodeURIComponent(id)}/quota`, 'POST');
  const quota = quotaFromResponse(payload);
  account.quota = quota;
  renderAccounts();
  const [summary] = quotaSummary(quota);
  statusMessage(`${id}: ${summary}. Quota queries update a read-only cache; they do not reset provider quotas.`);
}

async function runBulkQuotaRefresh() {
  const ids = selectedIds();
  const results = [];
  for (const id of ids) {
    try {
      const payload = await api(`/accounts/${encodeURIComponent(id)}/quota`, 'POST');
      const quota = quotaFromResponse(payload);
      const account = state.accounts.find(item => item.id === id);
      if (account) account.quota = quota;
      results.push(`${id}: ${quota ? quotaSummary(quota)[0] : 'Quota unknown'}`);
    } catch (error) {
      results.push(`${id}: query failed (${error.message})`);
    }
    renderAccounts();
  }
  statusMessage(`Quota refresh complete: ${results.join('; ')}`);
}

function handleBulkAction(action) {
  const ids = selectedIds();
  if (!ids.length) return;
  if (action === 'refresh_quota') {
    run(runBulkQuotaRefresh, $('[data-bulk-action="refresh_quota"]'));
    return;
  }
  if (action === 'enable' || action === 'disable') {
    run(async () => {
      await api('/accounts/bulk', 'POST', { ids, action });
      await loadData();
      statusMessage(action === 'enable' ? 'Selected accounts enabled.' : 'Selected accounts disabled.');
    }, $(`[data-bulk-action="${action}"]`));
    return;
  }
  const descriptions = {
    reset_state: ['Clear local state', 'Clear local errors, cooldowns, and route rotation counters for the selected accounts?', 'Provider quotas are not reset and disabled accounts remain disabled.'],
    reset_usage: ['Clear local usage', 'Clear local CliWeave usage for the selected accounts?', 'Provider quota and usage records are not affected.'],
    remove: ['Remove account registrations', 'Remove the selected account registrations and their associated routes?', 'This preserves native directories, sign-in sessions, and credentials.'],
  };
  const [title, message, warning] = descriptions[action];
  openConfirm({ title, message: `${message} (${ids.length} accounts)`, warning, label: action === 'remove' ? 'Remove registration' : 'Confirm', action: async () => {
    await api('/accounts/bulk', 'POST', { ids, action });
    if (action === 'remove') ids.forEach(id => state.selectedAccounts.delete(id));
    await loadData();
    statusMessage(action === 'reset_state' ? 'Local state cleared. Provider quotas are unchanged.' : action === 'reset_usage' ? 'Local usage cleared. Provider records are unchanged.' : 'Account registrations removed. Native credentials are preserved.');
  }});
}

function accountButton(action, id) {
  return $$('#account-list [data-action]').find(button => button.dataset.action === action && button.dataset.id === id);
}

function accountAction(action, id) {
  const account = state.accounts.find(item => item.id === id);
  if (!account) return;
  if (action === 'refresh-quota') run(() => refreshQuotaForAccount(id), accountButton(action, id));
  if (action === 'check-account') run(async () => {
    const payload = await api(`/accounts/${encodeURIComponent(id)}/check`, 'POST');
    const result = hasValue(payload.status) ? payload.status : 'unknown';
    statusMessage(`${id}: authentication status ${result}. Authentication checks do not verify quota or successful inference.${hasValue(payload.message) ? ` ${payload.message}` : ''}`);
    await loadData();
  }, accountButton(action, id));
  if (action === 'edit-account') fillAccountForm(account);
  if (action === 'profile-route') openRouteForm(id);
  if (action === 'login-account') {
    if (canSignIn(account) || account.pending_login) showSignIn(account);
    else statusMessage(`Run cliweave account login ${id} in a terminal. To add a different ChatGPT account, use Add ChatGPT account.`);
  }
  if (action === 'reset-state') openConfirm({ title: 'Clear local state', message: `Clear local errors, cooldowns, and route rotation counters for account ${id}?`, warning: 'Provider quotas are not reset and disabled accounts remain disabled.', action: async () => {
    await api('/accounts/bulk', 'POST', { ids: [id], action: 'reset_state' });
    await loadData();
    statusMessage('Local state cleared. Provider quotas are unchanged.');
  }});
  if (action === 'reset-quota') openConfirm({ title: 'Use official Codex reset credit?',
    message: `Consume one available official reset credit for account ${id} and reset eligible provider quota windows?`,
    warning: 'This redeems an official provider reset credit and cannot be undone. Local state reset is a separate action.',
    label: 'Use reset credit', action: async () => {
      const payload = await api(`/accounts/${encodeURIComponent(id)}/reset-quota`, 'POST', {});
      await loadData();
      const refresh = payload.quota_refresh === 'updated' ? ' Quota refreshed.'
        : payload.quota_refresh === 'failed' ? ' Quota refresh failed; previous observation retained.' : '';
      statusMessage(`${id}: official reset outcome ${payload.outcome || 'unknown'}.${refresh}`);
    }});
}

function routeAction(action, alias, accountId) {
  if (action !== 'remove-route') return;
  openConfirm({ title: 'Remove model route', message: `Remove route ${alias}?`, warning: 'Only the CliWeave route registration is removed. Native accounts and model catalogs remain unchanged.', label: 'Remove route', action: async () => {
    await api(`/routes/${encodeURIComponent(alias)}?account_id=${encodeURIComponent(accountId || '')}`, 'DELETE');
    await loadData();
    statusMessage('Model route removed.');
  }});
}

async function loadSystem() {
  const details = $('#system-details'), commands = $('#system-commands');
  details.replaceChildren(); commands.replaceChildren();
  if (!state.key) { details.textContent = 'Connect to check deployment status.'; return; }
  try {
    const data = await api('/system');
    for (const [label, value] of [['Running version', data.running_version], ['Installed version', data.installed_version], ['Mode', data.mode], ['Listener (service host)', data.listen], ['State directory', data.home], ['Service', data.unit], ['Enabled / active', `${data.enabled} / ${data.active}`], ['Persistent after logout', data.linger]]) {
      const row = makeElement('div'); row.append(makeElement('dt', label), makeElement('dd', displayValue(value))); details.append(row);
    }
    for (const fix of data.fixes || []) details.append(makeElement('p', fix));
    const labels = {upgrade:'Upgrade', rollback:'Roll back', restart:'Restart', tunnel:'SSH tunnel (run locally)', uninstall:'Uninstall service (keep data)', foreground:'Foreground without systemd', health:'Health check'};
    for (const [key, label] of Object.entries(labels)) {
      const command = data.commands?.[key]; if (!command) continue;
      const row = makeElement('div'); row.append(makeElement('h4', label), makeElement('pre', command, 'code-block'));
      const button = makeElement('button', 'Copy', 'button button-secondary'); button.type = 'button';
      button.onclick = () => run(async () => { await navigator.clipboard.writeText(command); statusMessage('Command copied; not executed.'); }, button);
      row.append(button); commands.append(row);
    }
  } catch (error) { details.textContent = `Deployment check failed: ${error.message}. Run cliweave doctor on the service host.`; }
}

function switchTab(tab) {
  const panel = $(`#${tab}`);
  if (!panel) return;
  state.activeTab = tab;
  $$('.nav-item').forEach(button => {
    const selected = button.dataset.tab === tab;
    button.classList.toggle('is-active', selected);
    button.setAttribute('aria-selected', String(selected));
  });
  $$('.tab-panel').forEach(item => { item.hidden = item.id !== tab; });
  const titles = {
    overview: ['Overview', 'View instance status, account availability, and reported usage.'],
    accounts: ['Accounts', 'Register, check, and schedule native accounts without moving provider credentials.'],
    routes: ['Model routes', 'Connect stable aliases to registered accounts and native models.'],
    usage: ['Usage', 'View server-side aggregates of call outcomes and reported usage.'],
    integrate: ['Integration', 'View protocol endpoints for this origin and standalone deployment boundaries.'],
    plugins: ['Plugin marketplace', 'Install open-source rules and reports locally. Plugins start disabled. No scripts run or data leaves this instance.'],
    system: ['System', 'Check service status and copy maintenance commands.'],
  };
  if (tab === 'system') void loadSystem();
  if (tab === 'plugins') void run(loadPlugins);
  setText('#page-title', titles[tab][0]);
  setText('#page-description', titles[tab][1]);
}

function bindEvents() {
  $('#plugin-search').addEventListener('input', renderPlugins);
  $('#plugin-filter').addEventListener('change', renderPlugins);
  $('#plugin-import').addEventListener('click', () => $('#plugin-file').click());
  $('#plugin-file').addEventListener('change', event => {
    const file = event.target.files[0];
    event.target.value = '';
    void run(() => importPlugin(file));
  });
  $('.wordmark').addEventListener('click', event => {
    event.preventDefault();
    switchTab('overview');
  });
  $('#clear-endpoint').addEventListener('click', () => {
    delete state.usageFilters.endpoint;
    renderUsage();
    $('#usage-search').focus();
  });
  $('#group-usage').addEventListener('change', renderUsage);
  $('#access-form').addEventListener('submit', event => {
    event.preventDefault();
    const keyInput = $('#management-key');
    state.connectionGeneration += 1;
    state.key = keyInput.value;
    keyInput.value = '';
    run(async () => {
      if (!state.key) throw new Error('Enter the management key.');
      await loadData();
      statusMessage('Connected to the local control plane. Authentication, quota, and generation must be verified separately.');
    }, event.submitter);
  });
  $('#disconnect').addEventListener('click', () => {
    clearLocalState();
    statusMessage('Disconnected. The management key has been cleared from page memory.');
  });
  $('#global-refresh').addEventListener('click', event => run(async () => {
    await loadData();
    statusMessage('Lists refreshed. No quota queries were triggered automatically.');
  }, event.currentTarget));
  $$('.nav-item').forEach(button => button.addEventListener('click', () => switchTab(button.dataset.tab)));
  $$('[data-tab-jump]').forEach(button => button.addEventListener('click', () => switchTab(button.dataset.tabJump)));
  $('#add-account-button').addEventListener('click', () => fillAccountForm(null));
  $('#account-form').addEventListener('submit', submitAccountForm);
  $('#account-node-import').addEventListener('click', () => run(importAccountNodes, $('#account-node-import')));
  $('#account-node-delete').addEventListener('click', () => run(deleteSelectedAccountNode, $('#account-node-delete')));
  $('#account-modal').addEventListener('close', () => {
    state.nodeRequestGeneration += 1;
    $('#account-node-url').value = '';
  });
  $('#account-isolated').addEventListener('change', event => {
    $('#account-directory').disabled = event.target.checked;
  });
  $('#add-chatgpt').addEventListener('click', () => showSignIn(null));
  $('#signin-form').addEventListener('submit', event => {
    event.preventDefault();
    void beginSignIn($('#signin-id').value.trim(), true);
  });
  $('#signin-modal').addEventListener('close', () => {
    const pending = !$('#signin-cancel').hidden;
    clearSignIn();
    if (state.connected && pending) void run(loadData);
  });
  $('#signin-cancel').addEventListener('click', event => run(cancelSignIn, event.currentTarget));
  $('#signin-route').addEventListener('click', () => {
    const id = signIn.id;
    closeModal('signin-modal');
    openRouteForm(id);
  });
  $('#api-alias').addEventListener('change', renderExample);
  for (const [selector, source] of [['#copy-api-base', '#api-base'], ['#copy-api-example', '#api-example']]) {
    $(selector).addEventListener('click', event => run(async () => {
      await navigator.clipboard.writeText($(source).value || $(source).textContent);
      statusMessage('Copied. No credentials included.');
    }, event.currentTarget));
  }
  $('#add-route-button').addEventListener('click', () => openRouteForm());
  $('#route-account').addEventListener('change', () => {
    $('#native-models').replaceChildren();
    $('#route-model').value = $('#route-alias').value = $('#route-form-error').textContent = '';
  });
  $('#route-model').addEventListener('input', suggestAlias);
  $('#route-form').addEventListener('submit', submitRouteForm);
  $('#discover-models').addEventListener('click', event => run(async () => {
    $('#route-form-error').textContent = '';
    try { await discoverModels(); } catch (err) { $('#route-form-error').textContent = err.message; }
  }, event.currentTarget));
  $('#confirm-form').addEventListener('submit', submitConfirm);
  $$('[data-close-modal]').forEach(button => button.addEventListener('click', () => closeModal(button.dataset.closeModal)));
  $('#select-visible').addEventListener('click', () => {
    for (const account of filteredAccounts()) {
      if (state.selectedAccounts.size >= 100) break;
      state.selectedAccounts.add(account.id);
    }
    if (state.selectedAccounts.size >= 100) statusMessage('Select up to 100 accounts per batch. Clear the selection before processing the next batch.');
    renderAccounts();
  });
  $('#clear-selection').addEventListener('click', () => { state.selectedAccounts.clear(); renderAccounts(); });
  ['#account-search', '#account-provider-filter', '#account-status-filter'].forEach(selector => $(selector).addEventListener('input', event => {
    if (selector === '#account-search') state.accountFilters.search = event.target.value;
    if (selector === '#account-provider-filter') state.accountFilters.provider = event.target.value;
    if (selector === '#account-status-filter') state.accountFilters.status = event.target.value;
    renderAccounts();
  }));
  $('#clear-account-filters').addEventListener('click', () => {
    state.accountFilters = { search: '', provider: 'all', status: 'all' };
    $('#account-search').value = '';
    $('#account-provider-filter').value = 'all';
    $('#account-status-filter').value = 'all';
    renderAccounts();
  });
  $('#usage-search').addEventListener('input', event => { state.usageFilters.search = event.target.value; renderUsage(); });
  $('#usage-outcome-filter').addEventListener('change', event => { state.usageFilters.outcome = event.target.value; renderUsage(); });
  $('#account-list').addEventListener('change', event => {
    const checkbox = event.target.closest('[data-account-select]');
    if (!checkbox) return;
    if (checkbox.checked && state.selectedAccounts.size >= 100) {
      checkbox.checked = false;
      statusMessage('Select up to 100 accounts per batch.', 'error');
    } else if (checkbox.checked) state.selectedAccounts.add(checkbox.dataset.accountSelect);
    else state.selectedAccounts.delete(checkbox.dataset.accountSelect);
    renderAccounts();
  });
  $('#account-list').addEventListener('click', event => {
    const button = event.target.closest('[data-action]');
    if (!button) return;
    accountAction(button.dataset.action, button.dataset.id);
  });
  $('#route-list').addEventListener('click', event => {
    const button = event.target.closest('[data-action]');
    if (!button) return;
    routeAction(button.dataset.action, button.dataset.id, button.dataset.accountId);
  });
  $$('[data-bulk-action]').forEach(button => button.addEventListener('click', () => handleBulkAction(button.dataset.bulkAction)));
  $('#theme-toggle').addEventListener('click', () => {
    const root = document.documentElement;
    const current = root.dataset.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    root.dataset.theme = current === 'dark' ? 'light' : 'dark';
    $('#theme-toggle').textContent = root.dataset.theme === 'dark' ? '☾' : '☼';
    $('#theme-toggle').setAttribute('aria-label', root.dataset.theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
  });
  ['account-modal', 'route-modal', 'confirm-modal'].forEach(id => {
    const dialog = $(`#${id}`);
    dialog.addEventListener('click', event => { if (event.target === dialog) closeModal(id); });
  });
}

function init() {
  setConnection(false);
  renderIntegration();
  renderAll();
  switchTab('overview');
  bindEvents();
  const key = new URLSearchParams(window.location.hash.slice(1)).get('key');
  if (key) {
    window.history.replaceState(null, '', window.location.pathname + window.location.search);
    state.key = key;
    void run(() => loadData());
  }
}

init();
