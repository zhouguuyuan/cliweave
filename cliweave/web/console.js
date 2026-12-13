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
  activeTab: 'overview',
  accountFilters: { search: '', provider: 'all', status: 'all' },
  usageFilters: { search: '', outcome: 'all' },
  selectedAccounts: new Set(),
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

function displayValue(value, unknown = '未知') {
  return hasValue(value) ? String(value) : unknown;
}

function numberValue(value, unknown = '未知') {
  return isNumber(value) ? value.toLocaleString('zh-CN') : unknown;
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
  ['#connection-label', '#sidebar-connection-label'].forEach(selector => setText(selector, connected ? '已连接' : '未连接'));
  ['#connection-state', '#sidebar-connection-dot'].forEach(selector => {
    const element = $(selector);
    if (element) element.classList.toggle('is-connected', connected);
  });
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
    statusMessage(error instanceof Error ? error.message : '操作失败。', true);
  } finally {
    setBusy(button, false);
  }
}

async function api(path, method = 'GET', body) {
  if (!state.key) throw new Error('请先输入 CliWeave 管理密钥。');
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
    throw new Error('无法连接本机控制面，请确认服务正在运行。');
  }
  if (generation !== state.connectionGeneration || !state.key) throw new Error('连接已更改，旧请求结果已丢弃。');
  if (response.status === 401) clearLocalState();
  const contentType = response.headers.get('content-type') || '';
  const payload = contentType.includes('json') ? await response.json() : null;
  if (response.ok && generation !== state.connectionGeneration) throw new Error('连接已更改，旧请求结果已丢弃。');
  if (!response.ok) {
    const message = payload && payload.error && payload.error.message;
    throw new Error(message || `请求失败：${response.status}`);
  }
  return payload || {};
}

function epochDate(epoch) {
  if (!isNumber(epoch)) return '未知时间';
  const milliseconds = epoch < 100000000000 ? epoch * 1000 : epoch;
  const date = new Date(milliseconds);
  if (Number.isNaN(date.getTime())) return '未知时间';
  return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

function relativeUpdated(epoch) {
  if (!isNumber(epoch)) return '未知时间';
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
  if (account.authentication === 'authenticated') return ['已认证', 'status-good'];
  if (account.authentication === 'error') return ['认证错误', 'status-error'];
  return ['认证未知', 'status-warn'];
}

function quotaSummary(quota) {
  if (!quota || quota.status !== 'known') {
    if (!quota) return ['额度未知', 'status-warn'];
    if (quota.status === 'unsupported') return ['额度查询不支持', 'status-warn'];
    if (quota.status === 'error') return ['额度查询错误', 'status-error'];
    return ['额度未知', 'status-warn'];
  }
  if (quota.refresh_error) return ['额度刷新失败，保留旧观测', 'status-warn'];
  if (quota.stale) return ['额度观测已过期', 'status-warn'];
  if (quota.ordinary_usage_allowed === false) return ['供应商额度受限', 'status-error'];
  return ['额度已读取', 'status-good'];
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
  if (!account.enabled) return ['已停用', 'status-warn'];
  if (isNumber(account.cooldown_until) && account.cooldown_until > Date.now() / 1000) return ['本地冷却中', 'status-warn'];
  if (account.quota && account.quota.ordinary_usage_allowed === false) return ['供应商额度受限', 'status-error'];
  if (account.authentication === 'error' || hasValue(account.last_error_code)) return ['有错误', 'status-error'];
  if (account.authentication === 'authenticated') return ['已启用', 'status-good'];
  return ['状态未知', 'status-warn'];
}

function renderQuota(quota) {
  const wrapper = makeElement('div', undefined, 'quota-block');
  const heading = makeElement('div', undefined, 'quota-heading');
  const [summary, summaryClass] = quotaSummary(quota);
  heading.append(makeElement('strong', '额度窗口'), createPill(summary, summaryClass));
  wrapper.append(heading);
  if (!quota || quota.status !== 'known' || !Array.isArray(quota.windows) || !quota.windows.length) {
    const unknown = makeElement('div', undefined, `quota-unknown ${quota && quota.status === 'error' ? 'quota-error' : ''}`.trim());
    const title = quota && quota.status === 'unsupported' ? '供应商不支持只读额度查询' : quota && quota.status === 'error' ? '额度查询返回错误' : '额度未知';
    appendText(unknown, 'strong', title);
    const reason = quota && (quota.message || quota.error || quota.refresh_error);
    appendText(unknown, 'span', reason || '尚未执行额度查询，或服务端没有返回可用窗口。');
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
    const amountText = hasRemaining ? `剩余 ${window.remaining_percent}%` : hasUsed ? `已用 ${window.used_percent}%` : '数值未知';
    appendText(rowHead, 'span', amountText);
    row.append(rowHead);
    if (amount !== null) {
      const progress = document.createElement('progress');
      progress.max = 100;
      progress.value = amount;
      progress.setAttribute('aria-label', `${displayValue(window.name || window.id)}：${amountText}`);
      row.append(progress);
    } else {
      const unknown = makeElement('div', '该窗口没有返回百分比。', 'quota-unknown');
      row.append(unknown);
    }
    const resetText = isNumber(window.resets_at) ? `重置时间：${epochDate(window.resets_at)}` : '重置时间：未知';
    const scopeText = hasValue(window.scope) ? ` · 范围：${window.scope}` : '';
    appendText(row, 'div', resetText + scopeText, 'quota-reset');
    wrapper.append(row);
  });
  if (quota.stale) appendText(wrapper, 'div', `缓存检查时间：${epochDate(quota.checked_at)}`, 'quota-reset');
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
  checkbox.setAttribute('aria-label', `选择账号 ${account.id}`);
  head.append(checkbox);
  const heading = makeElement('div', undefined, 'account-heading');
  appendText(heading, 'h3', hasValue(account.label) ? account.label : account.id);
  appendText(heading, 'span', account.id, 'account-id');
  head.append(heading);
  const actions = makeElement('div', undefined, 'account-actions');
  actions.append(
    createActionButton('刷新额度', 'refresh-quota', account.id),
    createActionButton('认证检查', 'check-account', account.id),
    createActionButton('编辑', 'edit-account', account.id),
    createActionButton('清除状态', 'reset-state', account.id),
    createActionButton('原生登录命令', 'login-account', account.id),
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
    ['原生目录', hasValue(account.directory) ? account.directory : '当前原生默认目录'],
    ['优先级 / 权重', `${displayValue(account.priority)} / ${displayValue(account.weight)}`],
    ['认证检查', isNumber(account.auth_checked) ? epochDate(account.auth_checked) : '尚未检查'],
    ['本地冷却', isNumber(account.cooldown_until) && account.cooldown_until > Date.now() / 1000 ? `至 ${epochDate(account.cooldown_until)}` : '无生效中的冷却'],
    ['历史生成', isNumber(account.last_success_at) ? `成功于 ${epochDate(account.last_success_at)}` : '尚无成功记录'],
  ];
  if (hasValue(account.last_error_code)) detailEntries.push(['最近错误', `${account.last_error_code}${isNumber(account.last_error_at) ? ` · ${epochDate(account.last_error_at)}` : ''}`]);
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
    appendText(empty, 'span', state.accounts.length ? '没有匹配账号' : '◎', 'empty-mark');
    appendText(empty, 'strong', state.accounts.length ? '筛选条件没有匹配项' : '尚未登记账号');
    appendText(empty, 'p', state.accounts.length ? '清除筛选后查看全部账号。' : '新增账号或从终端执行 cliweave account add。');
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
    const option = makeElement('option', '先登记账号');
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
    appendText(empty, 'strong', '尚未配置模型路由');
    appendText(empty, 'p', '新增路由后，前端可以使用稳定的模型别名。');
    host.append(empty);
    return;
  }
  state.routes.forEach(route => {
    const card = makeElement('article', undefined, 'route-card');
    const alias = makeElement('div');
    appendText(alias, 'div', route.alias, 'route-alias');
    alias.append(createPill(route.enabled ? '已启用' : '已停用', route.enabled ? 'status-good' : 'status-warn'));
    const account = state.accounts.find(item => item.id === route.account_id);
    const accountText = makeElement('div', `${displayValue(route.account_id)}${account ? ` · ${providerName(account.provider)}` : ''}`, 'route-account');
    const model = makeElement('div', displayValue(route.model), 'route-model');
    const actions = makeElement('div', undefined, 'route-actions');
    actions.append(createActionButton('移除', 'remove-route', route.alias, true));
    actions.firstChild.dataset.accountId = route.account_id || '';
    card.append(alias, accountText, model, actions);
    host.append(card);
  });
}

function outcomeLabel(outcome) {
  return hasValue(outcome) ? String(outcome) : '未知结果';
}

function filteredUsage() {
  const { search, outcome } = state.usageFilters;
  const needle = search.trim().toLocaleLowerCase();
  return state.usage.filter(item => {
    const haystack = `${displayValue(item.account_id)} ${displayValue(item.alias)}`.toLocaleLowerCase();
    return (!needle || haystack.includes(needle)) && (outcome === 'all' || outcomeLabel(item.outcome) === outcome);
  });
}

function renderUsage() {
  const host = $('#usage-list');
  if (!host) return;
  host.replaceChildren();
  const rows = filteredUsage();
  if (!rows.length) {
    const empty = makeElement('div', undefined, 'empty-state');
    appendText(empty, 'span', '▤', 'empty-mark');
    appendText(empty, 'strong', state.usage.length ? '筛选条件没有匹配项' : '尚未有调用统计');
    appendText(empty, 'p', state.usage.length ? '清除筛选后查看全部统计。' : '服务端返回调用后，这里才会显示真实聚合数据。');
    host.append(empty);
    return;
  }
  const table = document.createElement('table');
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['账号 / 别名', '结果', '回合数', '输入 token', '输出 token', '已知用量', '最近更新'].forEach(label => headRow.append(makeElement('th', label)));
  head.append(headRow);
  table.append(head);
  const body = document.createElement('tbody');
  rows.forEach(item => {
    const row = document.createElement('tr');
    const identity = document.createElement('td');
    appendText(identity, 'strong', `${displayValue(item.account_id)} / ${displayValue(item.alias)}`);
    const outcome = makeElement('td', outcomeLabel(item.outcome));
    const count = makeElement('td', numberValue(item.count), 'numeric');
    const input = makeElement('td', numberValue(item.input_tokens), isNumber(item.input_tokens) ? 'numeric' : 'unknown-number');
    const output = makeElement('td', numberValue(item.output_tokens), isNumber(item.output_tokens) ? 'numeric' : 'unknown-number');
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
  if (!state.overview) {
    const empty = makeElement('div', undefined, 'empty-state empty-state-card');
    appendText(empty, 'strong', '连接后查看实例概览');
    appendText(empty, 'p', '这里仅显示服务端真实返回的数据。');
    grid.append(empty);
  } else {
    const overview = state.overview;
    grid.append(
      metricCard('账号', overview.accounts, '已登记的原生目录'),
      metricCard('启用', overview.enabled_accounts, '允许新回合选用'),
      metricCard('会话', overview.active_sessions, '当前活动会话'),
      metricCard('模型', overview.models, '已配置且启用的别名'),
      metricCard('完成', overview.completed_rounds, '成功结束的回合'),
      metricCard('失败', overview.failed_rounds, '未成功结束的回合'),
      metricCard('已知用量', overview.usage_known_rounds, '原生报告用量的回合'),
      metricCard('输入 token', overview.input_tokens, '仅汇总已报告用量'),
    );
  }
  const summary = $('#overview-account-summary');
  summary.replaceChildren();
  if (!state.accounts.length) {
    appendText(summary, 'p', state.connected ? '服务端没有返回登记账号。' : '连接后显示账号状态。', 'empty-state');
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
  if (hasValue(value.description)) entries.push(['描述', value.description]);
  ['protocols', 'backends', 'features', 'plugins'].forEach(key => {
    if (Array.isArray(value[key])) entries.push([key, value[key].map(item => typeof item === 'object' ? JSON.stringify(item) : String(item)).join('、')]);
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
    appendText(host, 'p', state.connected ? '服务端没有返回可展示的 capabilities 字段。' : '连接后读取基本协议与后端描述。', 'empty-state');
    return;
  }
  entries.forEach(([label, value]) => {
    const item = makeElement('div', undefined, 'capability-item');
    const content = makeElement('span');
    appendText(content, 'strong', `${label}：`);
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
}

function renderAll() {
  renderOverview();
  renderAccounts();
  syncRouteAccountOptions($('#route-account') ? $('#route-account').value : '');
  renderRoutes();
  renderUsage();
  renderIntegration();
  if (state.activeTab === 'system') void loadSystem();
}

function updateOutcomeOptions() {
  const select = $('#usage-outcome-filter');
  if (!select) return;
  const current = state.usageFilters.outcome;
  const outcomes = Array.from(new Set(state.usage.map(item => outcomeLabel(item.outcome))));
  select.replaceChildren(makeElement('option', '全部结果'));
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
  if (!state.key) throw new Error('请先输入 CliWeave 管理密钥。');
  const [overview, accounts, routes, usage, capabilities] = await Promise.all([
    api('/overview'),
    api('/accounts'),
    api('/routes'),
    api('/usage'),
    api('/capabilities'),
  ]);
  state.overview = overview;
  state.accounts = Array.isArray(accounts.data) ? accounts.data : [];
  state.routes = Array.isArray(routes.data) ? routes.data : [];
  state.usage = Array.isArray(usage.data) ? usage.data : [];
  state.capabilities = capabilities;
  const validIds = new Set(state.accounts.map(account => account.id));
  state.selectedAccounts = new Set(Array.from(state.selectedAccounts).filter(id => validIds.has(id)));
  updateOutcomeOptions();
  renderAll();
  setConnection(true);
  setText('#last-updated', `刚刚更新 · ${new Intl.DateTimeFormat('zh-CN', { timeStyle: 'short' }).format(new Date())}`);
}

function clearLocalState() {
  state.connectionGeneration += 1;
  state.key = '';
  state.connected = false;
  state.accounts = [];
  state.routes = [];
  state.usage = [];
  state.overview = null;
  state.capabilities = null;
  state.selectedAccounts.clear();
  $('#management-key').value = '';
  setConnection(false);
  setText('#last-updated', '尚未读取');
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

function fillAccountForm(account) {
  const form = $('#account-form');
  state.editingAccountId = account ? account.id : null;
  form.reset();
  $('#account-modal-title').textContent = account ? '编辑账号' : '新增账号';
  $('#account-modal-description').textContent = account ? '账号 ID、客户端和原生目录不可修改；这里只保存本地调度偏好。' : '只登记原生目录引用，不读取或复制其中的 token。';
  $('#account-submit').textContent = account ? '保存更改' : '登记账号';
  $('#edit-only-fields').hidden = !account;
  $('#account-id').disabled = Boolean(account);
  $('#account-provider').disabled = Boolean(account);
  $('#account-directory').disabled = Boolean(account);
  $('#account-isolated').disabled = Boolean(account);
  $('#account-id').value = account ? account.id : '';
  $('#account-provider').value = account ? account.provider : 'claude';
  $('#account-directory').value = account && hasValue(account.directory) ? account.directory : '';
  $('#account-isolated').checked = false;
  $('#account-label').value = account && hasValue(account.label) ? account.label : '';
  $('#account-tags').value = account && Array.isArray(account.tags) ? account.tags.join(', ') : '';
  $('#account-priority').value = account && isNumber(account.priority) ? account.priority : '';
  $('#account-weight').value = account && isNumber(account.weight) ? account.weight : '';
  $('#account-enabled').checked = account ? account.enabled !== false : true;
  $('#account-form-error').textContent = '';
  openModal('account-modal');
  $('#account-id').focus();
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
  const submit = $('#account-submit');
  await run(async () => {
    if (state.editingAccountId) {
      await api(`/accounts/${encodeURIComponent(state.editingAccountId)}`, 'PATCH', accountPatchFromForm(form));
      closeModal('account-modal');
      await loadData();
      statusMessage('账号本地调度设置已保存。');
      return;
    }
    const id = String(data.get('id') || '').trim();
    const provider = String(data.get('provider') || '');
    const directory = String(data.get('directory') || '').trim();
    const isolated = data.get('isolated') === 'on';
    const body = { id, provider };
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
        statusMessage(`账号 ${id} 已登记，但偏好保存失败；请编辑现有账号，不要重复登记。${failure.message}`, 'error');
        return;
      }
    }
    closeModal('account-modal');
    await loadData();
    statusMessage('账号已登记；原生登录和推理尚未验证。');
  }, submit);
  if (!state.connected) error.textContent = '操作失败，请检查管理密钥和服务状态。';
}

function openRouteForm() {
  $('#route-form').reset();
  $('#route-form-error').textContent = '';
  $('#native-models').replaceChildren();
  syncRouteAccountOptions('');
  $('#route-enabled').checked = true;
  openModal('route-modal');
  $('#route-alias').focus();
}

async function discoverModels(button) {
  const accountId = $('#route-account').value;
  if (!accountId) throw new Error('请先登记并选择账号。');
  const payload = await api(`/accounts/${encodeURIComponent(accountId)}/models`);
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
  if (defaultModel && hasValue(defaultModel.id)) $('#route-model').value = defaultModel.id;
  statusMessage(models.length ? `已读取 ${models.length} 个原生模型目录项；不代表有额度或生成成功。` : '原生模型目录没有返回模型。');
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
  await run(async () => {
    await api('/routes', 'POST', body);
    closeModal('route-modal');
    await loadData();
    statusMessage('模型路由已保存。');
  }, event.submitter);
}

function openConfirm({ title, message, warning, label = '确认', action }) {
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
  if (!account) throw new Error('账号已不在当前列表中。');
  const payload = await api(`/accounts/${encodeURIComponent(id)}/quota`, 'POST');
  const quota = quotaFromResponse(payload);
  account.quota = quota;
  renderAccounts();
  const [summary] = quotaSummary(quota);
  statusMessage(`${id}：${summary}。额度查询是只读缓存，不会重置供应商额度。`);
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
      results.push(`${id}：${quota ? quotaSummary(quota)[0] : '额度未知'}`);
    } catch (error) {
      results.push(`${id}：查询失败（${error.message}）`);
    }
    renderAccounts();
  }
  statusMessage(`额度刷新完成：${results.join('；')}`);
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
      statusMessage(action === 'enable' ? '已启用所选账号。' : '已停用所选账号。');
    }, $(`[data-bulk-action="${action}"]`));
    return;
  }
  const descriptions = {
    reset_state: ['清除本地状态', '确认清除所选账号的本地错误、冷却和路由轮换计数？', '不会重置供应商额度，也不会启用已停用账号。'],
    reset_usage: ['清空本地统计', '确认清空所选账号的 CliWeave 本地统计？', '这不会清除供应商侧的额度或使用记录。'],
    remove: ['移除账号登记', '确认移除所选账号的登记及关联路由？', '此操作不删除原生目录、不退出登录，也不删除原生凭据。'],
  };
  const [title, message, warning] = descriptions[action];
  openConfirm({ title, message: `${message}（${ids.length} 个账号）`, warning, label: action === 'remove' ? '移除登记' : '确认', action: async () => {
    await api('/accounts/bulk', 'POST', { ids, action });
    if (action === 'remove') ids.forEach(id => state.selectedAccounts.delete(id));
    await loadData();
    statusMessage(action === 'reset_state' ? '已清除本地状态；供应商额度未改变。' : action === 'reset_usage' ? '已清空本地统计；供应商记录未改变。' : '账号登记已移除，原生凭据未删除。');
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
    statusMessage(`${id}：认证状态 ${result}。认证检查不等于额度或推理验收。${hasValue(payload.message) ? ` ${payload.message}` : ''}`);
    await loadData();
  }, accountButton(action, id));
  if (action === 'edit-account') fillAccountForm(account);
  if (action === 'login-account') statusMessage(`请在终端执行：cliweave account login ${id}。浏览器不会执行供应商登录。`);
  if (action === 'reset-state') openConfirm({ title: '清除本地状态', message: `确认清除账号 ${id} 的本地错误、冷却和路由轮换计数？`, warning: '不会重置供应商额度，也不会启用已停用账号。', action: async () => {
    await api('/accounts/bulk', 'POST', { ids: [id], action: 'reset_state' });
    await loadData();
    statusMessage('已清除本地状态；供应商额度未改变。');
  }});
}

function routeAction(action, alias, accountId) {
  if (action !== 'remove-route') return;
  openConfirm({ title: '移除模型路由', message: `确认移除路由 ${alias}？`, warning: '只移除 CliWeave 路由登记，不修改原生账号或模型目录。', label: '移除路由', action: async () => {
    await api(`/routes/${encodeURIComponent(alias)}?account_id=${encodeURIComponent(accountId || '')}`, 'DELETE');
    await loadData();
    statusMessage('模型路由已移除。');
  }});
}

async function loadSystem() {
  const details = $('#system-details'), commands = $('#system-commands');
  details.replaceChildren(); commands.replaceChildren();
  if (!state.key) { details.textContent = '连接后检查部署状态。'; return; }
  try {
    const data = await api('/system');
    for (const [label, value] of [['运行版本', data.running_version], ['安装版本', data.installed_version], ['运行方式', data.mode], ['监听（服务主机）', data.listen], ['状态目录', data.home], ['服务', data.unit], ['启用 / 运行', `${data.enabled} / ${data.active}`], ['注销后常驻', data.linger]]) {
      const row = makeElement('div'); row.append(makeElement('dt', label), makeElement('dd', displayValue(value))); details.append(row);
    }
    for (const fix of data.fixes || []) details.append(makeElement('p', fix));
    const labels = {upgrade:'升级', rollback:'回退版本', restart:'重启', tunnel:'SSH 隧道（在本地电脑执行）', uninstall:'卸载服务（保留数据）', foreground:'无 systemd 前台运行', health:'健康检查'};
    for (const [key, label] of Object.entries(labels)) {
      const command = data.commands?.[key]; if (!command) continue;
      const row = makeElement('div'); row.append(makeElement('h4', label), makeElement('pre', command, 'code-block'));
      const button = makeElement('button', '复制', 'button button-secondary'); button.type = 'button';
      button.onclick = () => run(async () => { await navigator.clipboard.writeText(command); statusMessage('命令已复制，未执行。'); }, button);
      row.append(button); commands.append(row);
    }
  } catch (error) { details.textContent = `部署检查失败：${error.message}。请在服务主机运行 cliweave doctor。`; }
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
    overview: ['概览', '查看实例状态、账号可用性与已报告用量。'],
    accounts: ['账号管理', '登记、检查和调度原生账号；不搬运供应商凭据。'],
    routes: ['模型路由', '用稳定别名连接真实账号与原生模型目录。'],
    usage: ['调用统计', '查看服务端聚合的调用结果与已报告用量。'],
    integrate: ['接入与插件', '查看当前 origin 的协议地址和独立部署边界。'],
    system: ['部署与系统', '检查服务主机的真实状态；管理命令只复制、不执行。'],
  };
  if (tab === 'system') void loadSystem();
  setText('#page-title', titles[tab][0]);
  setText('#page-description', titles[tab][1]);
}

function bindEvents() {
  $('#access-form').addEventListener('submit', event => {
    event.preventDefault();
    const keyInput = $('#management-key');
    state.connectionGeneration += 1;
    state.key = keyInput.value;
    keyInput.value = '';
    run(async () => {
      if (!state.key) throw new Error('请输入管理密钥。');
      await loadData();
      statusMessage('已连接本机控制面。账号认证、额度和生成状态需分别验证。');
    }, event.submitter);
  });
  $('#disconnect').addEventListener('click', () => {
    clearLocalState();
    statusMessage('已断开，页面内存中的管理密钥已清除。');
  });
  $('#global-refresh').addEventListener('click', event => run(async () => {
    await loadData();
    statusMessage('已刷新列表；没有自动触发额度查询。');
  }, event.currentTarget));
  $$('.nav-item').forEach(button => button.addEventListener('click', () => switchTab(button.dataset.tab)));
  $$('[data-tab-jump]').forEach(button => button.addEventListener('click', () => switchTab(button.dataset.tabJump)));
  $('#add-account-button').addEventListener('click', () => fillAccountForm(null));
  $('#account-form').addEventListener('submit', submitAccountForm);
  $('#add-route-button').addEventListener('click', openRouteForm);
  $('#route-form').addEventListener('submit', submitRouteForm);
  $('#discover-models').addEventListener('click', event => run(() => discoverModels(event.currentTarget), event.currentTarget));
  $('#confirm-form').addEventListener('submit', submitConfirm);
  $$('[data-close-modal]').forEach(button => button.addEventListener('click', () => closeModal(button.dataset.closeModal)));
  $('#select-visible').addEventListener('click', () => {
    for (const account of filteredAccounts()) {
      if (state.selectedAccounts.size >= 100) break;
      state.selectedAccounts.add(account.id);
    }
    if (state.selectedAccounts.size >= 100) statusMessage('每批最多选择 100 个账号；可清除选择后操作下一批。');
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
      statusMessage('每批最多选择 100 个账号。', 'error');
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
    const current = root.dataset.theme;
    root.dataset.theme = current === 'dark' ? 'light' : 'dark';
    $('#theme-toggle').textContent = root.dataset.theme === 'dark' ? '☾' : '☼';
    $('#theme-toggle').setAttribute('aria-label', root.dataset.theme === 'dark' ? '切换到浅色主题' : '切换到深色主题');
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
