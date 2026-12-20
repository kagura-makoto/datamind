'use strict';

(() => {
  const $ = selector => document.querySelector(selector);
  const state = { user: null, model: null, tasks: [], task: null, sample: null, tab: 'data', mode: 'local', busy: false, viewTask: null, viewRunId: null, pages: { data: 1, result: 1 } };
  const PAGE_SIZE = 10;
  const dialog = $('#dialog');
  const mobileQuery = window.matchMedia('(max-width: 680px)');
  let lastDialogFocus = null;
  let toastId = 0;

  function el(tag, attributes = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attributes)) {
      if (key === 'className') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2).toLowerCase(), value);
      else if (key === 'dataset') Object.assign(node.dataset, value);
      else if (key === 'checked' || key === 'disabled' || key === 'hidden' || key === 'required' || key === 'multiple') node[key] = Boolean(value);
      else node.setAttribute(key, value);
    }
    for (const child of children.flat(Infinity)) {
      if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }
  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon'); svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', `#i-${name}`); svg.append(use); return svg;
  }
  function button(label, action, style = '', symbol = null) {
    return el('button', { type: 'button', className: `button ${style}`.trim(), dataset: { action, lock: '' } }, symbol ? icon(symbol) : null, label);
  }
  function format(value) {
    if (typeof value === 'number' && Number.isFinite(value)) return value.toLocaleString('zh-CN', { maximumFractionDigits: 4 });
    if (typeof value === 'boolean') return value ? 'true' : 'false';
    return value == null ? '—' : String(value);
  }
  function date(value) {
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? '' : parsed.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
  }
  function notify(message, error = false) {
    const id = ++toastId;
    const node = el('div', { className: `toast${error ? ' error' : ''}`, id: `toast-${id}` }, icon(error ? 'close' : 'check'), el('p', {}, message), el('button', { type: 'button', 'aria-label': '关闭通知', onclick: () => node.remove() }, '×'));
    $('#toast-stack').append(node);
    setTimeout(() => node.remove(), error ? 11000 : 6000);
  }
  async function api(path, options = {}) {
    const method = options.method || 'GET';
    const headers = { ...(options.headers || {}) };
    if (method !== 'GET') headers['X-DataMind'] = '1';
    let body = options.body;
    if (body !== undefined && !(body instanceof ArrayBuffer)) { headers['Content-Type'] = 'application/json'; body = JSON.stringify(body); }
    let response;
    try { response = await fetch(`/api${path}`, { method, headers, body, credentials: 'same-origin' }); }
    catch { throw new Error('暂时无法连接本地服务。请确认服务正在运行，再重试。'); }
    let result;
    try { result = await response.json(); }
    catch { throw new Error('服务没有返回有效的数据，请稍后重试。'); }
    if (!response.ok) { const error = new Error(result.error || '请求未完成，请重试。'); error.status = response.status; throw error; }
    return result;
  }
  function updateBusy() {
    document.querySelectorAll('[data-lock]').forEach(node => { node.disabled = state.busy || node.dataset.unavailable === 'true'; });
    dialog.querySelectorAll('button,input,select,textarea').forEach(node => { node.disabled = state.busy || node.dataset.unavailable === 'true'; });
    $('#prompt').disabled = state.busy;
    $('#analysis-mode').disabled = state.busy;
    $('#busy-banner').hidden = !state.busy;
    $('#main-content').setAttribute('aria-busy', String(state.busy));
  }
  async function run(label, work) {
    if (state.busy) return;
    state.busy = true; $('#busy-text').textContent = label; updateBusy();
    const formError = $('#dialog-error'); if (formError) formError.textContent = '';
    try { return await work(); }
    catch (error) {
      if (error.status === 401 && state.user) {
        state.user = null; state.model = null; state.tasks = []; state.task = null; state.viewTask = null; state.viewRunId = null;
        render(); openAuth('login');
        const errorNode = $('#dialog-error'); if (errorNode) errorNode.textContent = '登录已过期，请重新登录。';
      } else if (dialog.open && $('#dialog-error')) $('#dialog-error').textContent = error.message;
      else notify(error.message || '操作没有完成，请重试。', true);
    } finally { state.busy = false; updateBusy(); }
  }
  function openDialog(title, content) {
    if (!dialog.open) lastDialogFocus = document.activeElement;
    $('#dialog-title').textContent = title;
    $('#dialog-body').replaceChildren(...(Array.isArray(content) ? content : [content]));
    if (!dialog.open) dialog.showModal();
    setTimeout(() => { const focus = dialog.querySelector('input:not([type=checkbox]),select,textarea'); if (focus && !state.busy) focus.focus(); }, 20);
  }
  function closeDialog() {
    if (!dialog.open) return;
    dialog.close(); $('#dialog-body').replaceChildren();
    if (lastDialogFocus?.isConnected) lastDialogFocus.focus();
  }
  function formError() { return el('div', { className: 'form-error', id: 'dialog-error', role: 'alert' }); }
  function field(label, input, hint) {
    input.setAttribute('aria-label', label);
    if (hint) input.setAttribute('aria-description', hint);
    return el('label', { className: 'field' }, label, input, hint ? el('small', {}, hint) : null);
  }
  function input(attributes) { return el('input', attributes); }
  function select(options, value, attributes = {}) {
    const node = el('select', attributes);
    for (const option of options) {
      const pair = Array.isArray(option) ? option : [option, option];
      node.append(el('option', { value: pair[0] }, pair[1]));
    }
    if (value !== undefined) node.value = value;
    return node;
  }
  function requireUser() { if (state.user) return true; openAuth('register'); return false; }
  function hasData() { return Boolean(state.task?.dataset); }
  function currentDataset() {
    if (state.user) return state.task?.dataset || null;
    if (!state.sample) return null;
    return { filename: '2026_Q3_销售数据 · 内置示例', sheet: '销售明细', sheets: ['销售明细'], columns: state.sample.columns, rows: state.sample.rows, rowCount: state.sample.rows.length, columnCount: state.sample.columns.length };
  }
  function setTask(task) {
    state.task = task; state.viewTask = null; state.viewRunId = null; state.pages = { data: 1, result: 1 };
    render();
  }
  async function refreshTasks() {
    if (!state.user) return;
    const result = await api('/tasks'); state.tasks = result.tasks; renderTasks();
  }
  async function ensureTask(title = '新的数据分析') {
    if (state.task) return state.task;
    const result = await api('/tasks', { method: 'POST', body: { title } }); setTask(result.task); await refreshTasks(); return result.task;
  }

  function renderAccount() {
    const user = state.user;
    $('#account-name').textContent = user ? user.name : '访客空间';
    $('#account-desc').textContent = user ? '任务已保存到此工作空间' : '登录，保存你的分析';
    $('#account-avatar').textContent = user ? Array.from(user.name)[0] : '访';
    const header = $('#header-actions'); header.replaceChildren();
    header.append(el('span', { className: 'header-indicator' }, el('span'), '本地工作空间'));
    if (user) header.append(button(user.name, 'account', 'quiet'), button('退出登录', 'logout', 'small'));
    else header.append(button('登录', 'login', 'quiet'), button('免费创建账户', 'register', 'primary small'));
    $('#guest-notice').hidden = Boolean(user);
    $('#rename-button').hidden = !state.task || !user;
    $('#sample-badge').hidden = Boolean(user);
  }
  function renderTasks() {
    const list = $('#task-list'); list.replaceChildren(); $('#task-count').textContent = state.tasks.length;
    if (!state.user) {
      list.append(el('button', { type: 'button', className: 'task-button active', dataset: { action: 'workspace', lock: '' } }, icon('table'), el('span', { className: 'task-copy' }, el('strong', {}, '销售数据示例'), el('small', {}, '12 条记录 · 预览工作台'))));
      list.append(el('p', { className: 'sidebar-note' }, '每一次好分析，\n都从一个好问题开始。'));
    } else if (!state.tasks.length) list.append(el('p', { className: 'sidebar-note' }, '还没有任务。新建一个任务，开始探索你的数据。'));
    else for (const task of state.tasks) {
      list.append(el('button', { type: 'button', className: `task-button${state.task?.id === task.id ? ' active' : ''}`, dataset: { taskId: task.id, lock: '' }, title: task.title }, icon(task.filename ? 'table' : 'file'), el('span', { className: 'task-copy' }, el('strong', {}, task.title), el('small', {}, task.filename ? `${format(task.rowCount)} 条记录 · ${date(task.updatedAt)}` : '等待导入数据'))));
    }
    updateBusy();
  }
  function renderAgent() {
    const configured = Boolean(state.model?.configured);
    $('#connection-dot').classList.toggle('connected', configured);
    $('#model-status').textContent = configured ? `${state.model.model} · 已配置，可切换模型智能分析` : '本地工具已就绪 · 连接模型，解锁自然语言分析';
    $('#analysis-mode').value = state.mode;
    $('#mode-note').textContent = state.mode === 'local' ? '本地模式使用固定数据工具，每次基于原始数据计算；数据不会发送给模型。' : configured ? `将发送字段结构、统计摘要和汇总指标${state.model.sendSample ? '，另含最多 5 行样本和 20 行结果' : '；原始记录不发送'}。每次处理基于原始数据。` : '先配置 API Key，即可由模型理解需求并调用数据工具。';
    const messages = state.task?.messages || [];
    $('#conversation').hidden = !messages.length;
    $('#message-count').textContent = `· ${messages.length} 条`;
    const container = $('#messages'); container.replaceChildren();
    for (const item of messages) {
      container.append(el('div', { className: `message ${item.role === 'user' ? 'user' : 'assistant'}` }, el('div', { className: 'message-author' }, item.role === 'user' ? '你' : '数析助手'), el('p', {}, item.content)));
    }
    if (messages.length) requestAnimationFrame(() => { container.scrollTop = container.scrollHeight; });
  }
  function renderTable(container, table, pageKey, total) {
    container.replaceChildren();
    if (!table || !Array.isArray(table.columns)) return;
    const rows = table.rows || [], pageCount = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
    state.pages[pageKey] = Math.min(state.pages[pageKey] || 1, pageCount);
    const page = state.pages[pageKey], start = (page - 1) * PAGE_SIZE;
    const header = el('tr', {}, el('th', { scope: 'col', className: 'row-number' }, '#'));
    for (const column of table.columns) header.append(el('th', { scope: 'col', title: column }, column));
    const body = el('tbody');
    rows.slice(start, start + PAGE_SIZE).forEach((row, index) => {
      const tr = el('tr', {}, el('td', { className: 'row-number' }, start + index + 1));
      for (let i = 0; i < table.columns.length; i++) {
        const value = row[i]; tr.append(el('td', { className: typeof value === 'number' ? 'number' : value == null || value === '' ? 'empty-cell' : '', title: format(value) }, format(value)));
      }
      body.append(tr);
    });
    if (!rows.length) body.append(el('tr', {}, el('td', { colspan: table.columns.length + 1 }, '当前结果没有数据行。')));
    const tableNode = el('table', { className: 'data-table' }, el('thead', {}, header), body);
    container.append(el('div', { className: 'table-wrap', tabindex: '0', role: 'region', 'aria-label': pageKey === 'data' ? '原始数据表格，可横向滚动' : '处理结果表格，可横向滚动' }, tableNode));
    const controls = el('div', { className: 'pagination' });
    const prev = el('button', { type: 'button', disabled: page <= 1, 'aria-label': '上一页', onclick: () => { state.pages[pageKey]--; renderTable(container, table, pageKey, total); } }, '‹');
    const next = el('button', { type: 'button', disabled: page >= pageCount, 'aria-label': '下一页', onclick: () => { state.pages[pageKey]++; renderTable(container, table, pageKey, total); } }, '›');
    controls.append(prev, el('span', {}, `${page} / ${pageCount}`), next);
    const note = total > rows.length ? `已显示前 ${format(rows.length)} 行预览；完整数据可导出（共 ${format(total)} 行）` : rows.length >= 100 && total === undefined ? '预览最多 100 行；导出包含完整结果' : `${rows.length ? start + 1 : 0}–${Math.min(start + PAGE_SIZE, rows.length)} 行 / 预览 ${format(rows.length)} 行`;
    container.append(el('div', { className: 'table-footer' }, el('span', {}, note), controls));
  }
  function renderProfile(dataset) {
    const container = $('#profile-content'); container.replaceChildren();
    const profile = dataset.profile;
    if (!profile) {
      container.append(el('div', { className: 'profile-box' }, el('div', { className: 'profile-header' }, el('h3', {}, '关于这份示例')), el('div', { className: 'field-chips' }, el('span', { className: 'field-chip' }, '12 笔销售记录', el('small', {}, '2026 年第三季度')), el('span', { className: 'field-chip' }, '4 个区域', el('small', {}, '华东 / 华南 / 华北 / 西部')), el('span', { className: 'field-chip' }, '真实数据', el('small', {}, '登录后可以直接分析')))));
      return;
    }
    const chips = el('div', { className: 'field-chips' });
    const typeLabels = { number: '数值', numeric: '数值', string: '文本', text: '文本', date: '日期', boolean: '布尔', mixed: '混合', empty: '空列' };
    for (const f of profile.fields || []) chips.append(el('span', { className: 'field-chip', title: `唯一值 ${f.unique} · 缺失 ${f.missing}${f.mean !== undefined ? ` · 平均 ${format(f.mean)}` : ''}` }, f.name, el('small', {}, typeLabels[f.type] || f.type)));
    container.append(el('div', { className: 'profile-box' }, el('div', { className: 'profile-header' }, el('h3', {}, '字段识别'), el('div', { className: 'profile-stats' }, el('span', {}, '字段 ', el('b', {}, format(profile.columnCount))), el('span', {}, '缺失单元格 ', el('b', {}, format(profile.missingCells))), el('span', {}, '重复行 ', el('b', {}, format(profile.duplicateRows))))), chips));
  }
  function renderResult() {
    const container = $('#result-content'); container.replaceChildren();
    const task = state.viewTask || state.task, result = task?.result;
    if (!result) {
      container.append(el('div', { className: 'empty-panel' }, icon('chart'), el('h3', {}, '你的下一条洞察，从这里开始'), el('p', {}, state.user ? '在上方描述需求，或选择数据工具，生成真实的分析结果。' : '注册或登录后，使用示例数据开始第一次分析。'), button(state.user ? '查看数据概览' : '创建账户，开始分析', state.user ? 'overview' : 'register', 'primary', 'spark')));
      return;
    }
    if (state.viewRunId) container.append(el('div', { className: 'historical-banner' }, el('span', {}, '正在查看历史版本 · 继续分析仍使用原始数据。'), button('返回最新结果', 'latest-result', 'small')));
    container.append(el('div', { className: 'result-heading' }, el('h3', {}, result.title), button('导出结果', 'export-result', '', 'download')), el('p', { className: 'result-summary' }, result.summary));
    if (result.metrics?.length) {
      const metrics = el('div', { className: 'metrics' });
      for (const metric of result.metrics) metrics.append(el('div', { className: 'metric' }, el('span', {}, metric.label), el('strong', {}, format(metric.value))));
      container.append(metrics);
    }
    if (result.chart?.labels?.length) {
      const chart = result.chart, chartContainer = el('div', { className: 'result-chart' });
      chartContainer.append(el('div', { className: 'chart-heading' }, el('h3', {}, chart.label || '数据比较'), el('span', {}, `${chart.labels.length} 项`)));
      const max = Math.max(1, ...chart.values.map(value => Math.abs(Number(value)) || 0));
      chart.labels.slice(0, 30).forEach((label, index) => {
        const value = Number(chart.values[index]); const bar = el('div', { className: `chart-bar${value < 0 ? ' negative' : ''}` });
        bar.style.width = `${Math.max(0, Math.min(100, Math.abs(value || 0) / max * 100))}%`;
        chartContainer.append(el('div', { className: 'chart-row' }, el('span', { className: 'chart-label', title: String(label) }, label), el('div', { className: 'chart-track', 'aria-hidden': 'true' }, bar), el('span', { className: 'chart-number' }, format(value))));
      });
      if (chart.values.some(value => value < 0)) chartContainer.append(el('p', { className: 'chart-note' }, '条形长度表示绝对值，棕色表示负数。'));
      if (chart.labels.length > 30) chartContainer.append(el('p', { className: 'chart-note' }, '图表显示前 30 项，完整数据见导出文件。'));
      container.append(chartContainer);
    }
    if (result.table) {
      container.append(el('div', { className: 'section-heading' }, el('h3', {}, '处理结果'), el('span', { className: 'muted' }, '原始数据保持不变')));
      const tableContainer = el('div'); container.append(tableContainer); renderTable(tableContainer, result.table, 'result', result.table.rowCount ?? result.rowCount);
    }
    if (result.steps?.length) { container.append(el('h3', { className: 'history-section-title' }, '本次处理步骤'), buildSteps(result.steps)); }
  }
  function buildSteps(steps) {
    const list = el('ol', { className: 'step-list' });
    steps.forEach((step, index) => list.append(el('li', {}, el('span', { className: 'step-number' }, index + 1), el('div', {}, el('strong', {}, step.label), el('p', {}, step.detail)))));
    return list;
  }
  function renderHistory() {
    const container = $('#history-content'); container.replaceChildren(); const runs = state.task?.runs || [];
    $('#run-count').textContent = runs.length;
    if (!runs.length) { container.append(el('div', { className: 'empty-panel' }, icon('history'), el('h3', {}, '每一步处理，都有记录'), el('p', {}, '执行分析后，可以在这里回看处理步骤、查看历史结果并导出。'))); return; }
    container.append(el('div', { className: 'section-heading' }, el('h3', {}, '结果版本'), el('span', { className: 'muted' }, `${runs.length} 次处理 · 原始文件独立保留`)));
    const list = el('div', { className: 'history-list' });
    [...runs].sort((a, b) => new Date(b.createdAt) - new Date(a.createdAt)).forEach(runItem => {
      const view = el('button', { type: 'button', className: 'button small', dataset: { runId: runItem.id, lock: '' } }, '查看结果', icon('arrow'));
      list.append(el('div', { className: 'history-card' }, icon('file'), el('div', { className: 'history-copy' }, el('strong', {}, runItem.title), el('small', {}, `${date(runItem.createdAt)}${state.task.activeRunId === runItem.id ? ' · 当前版本' : ''}`)), view));
    });
    container.append(list);
    if (state.task.result?.steps?.length) container.append(el('h3', { className: 'history-section-title' }, '最新处理步骤'), buildSteps(state.task.result.steps));
  }
  function setTab(name, focus = false) {
    state.tab = name;
    for (const key of ['data', 'result', 'history']) {
      $(`#tab-${key}`).setAttribute('aria-selected', String(key === name)); $(`#tab-${key}`).tabIndex = key === name ? 0 : -1;
      $(`#panel-${key}`).hidden = key !== name;
    }
    if (focus) $(`#tab-${name}`).focus();
  }
  function renderData() {
    const dataset = currentDataset();
    $('#task-title').textContent = state.user ? state.task?.title || '我的数据工作台' : '销售数据示例';
    $('#task-subtitle').textContent = state.user ? '从一份数据，到一个清晰的答案。' : '先看看数据的样子，再开启你自己的分析。';
    $('#file-card').hidden = !dataset; $('#data-content').hidden = !dataset; $('#empty-data').hidden = Boolean(dataset);
    $('#export-button').hidden = !dataset;
    if (dataset) {
      $('#filename').textContent = dataset.filename;
      $('#file-meta').textContent = `${dataset.sheet || '数据表'} · ${format(dataset.rowCount)} 行 × ${format(dataset.columnCount)} 列${state.user ? '' : ' · 示例数据'}`;
      $('#sheet-picker').hidden = !state.user || dataset.sheets.length < 2;
      const sheets = $('#sheet-select'); sheets.replaceChildren();
      dataset.sheets.forEach(sheet => sheets.append(el('option', { value: sheet }, sheet))); sheets.value = dataset.sheet;
      $('#data-summary').textContent = `${format(dataset.rowCount)} 行 · ${format(dataset.columnCount)} 个字段`;
      renderTable($('#data-table'), dataset, 'data', dataset.rowCount); renderProfile(dataset);
    }
    renderResult(); renderHistory(); setTab(state.tab);
    $('#result-dot').hidden = !state.task?.result;
  }
  function render() { renderAccount(); renderTasks(); renderAgent(); renderData(); updateBusy(); }

  function openAuth(mode) {
    const register = mode === 'register';
    const name = input({ name: 'name', autocomplete: 'nickname', required: register, maxlength: '40', placeholder: '如何称呼你' });
    const email = input({ name: 'email', type: 'email', autocomplete: 'email', required: true, maxlength: '254', placeholder: 'you@example.com' });
    const password = input({ name: 'password', type: 'password', autocomplete: register ? 'new-password' : 'current-password', required: true, minlength: '8', maxlength: '128', placeholder: register ? '至少 8 个字符' : '输入你的密码' });
    const form = el('form', {}, el('p', { className: 'dialog-intro' }, register ? '给每一次探索留个位置。创建账户，保存数据与分析任务。' : '登录你的账户，继续上次的数据探索。'), register ? field('你的名字', name) : null, field('电子邮箱', email), field('密码', password, register ? '密码长度为 8–128 个字符。' : null), formError(), el('button', { type: 'submit', className: 'button primary wide' }, register ? '创建账户并进入' : '登录工作空间'), el('div', { className: 'dialog-switch' }, register ? '已有账户？' : '还没有账户？', el('button', { type: 'button', onclick: () => openAuth(register ? 'login' : 'register') }, register ? '登录' : '创建账户')));
    form.addEventListener('submit', event => {
      event.preventDefault(); if (!form.reportValidity()) return;
      run(register ? '正在创建账户…' : '正在登录…', async () => {
        const payload = { email: email.value.trim(), password: password.value };
        if (register) payload.name = name.value.trim();
        const result = await api(`/auth/${mode}`, { method: 'POST', body: payload });
        password.value = ''; state.user = result.user; state.task = null; state.viewTask = null; state.viewRunId = null; state.mode = 'local'; state.tab = 'data';
        closeDialog();
        const session = await api('/session'); state.model = session.model;
        await refreshTasks();
        if (state.tasks.length) { const initial = await api(`/tasks/${encodeURIComponent(state.tasks[0].id)}`); setTask(initial.task); }
        else render();
        notify(register ? '账户已创建。导入数据，开启你的第一次分析。' : `欢迎回来，${state.user.name}。`);
      });
    });
    openDialog(register ? '开启你的数据工作空间' : '欢迎回到数析', form);
  }
  function openAccount() {
    if (!state.user) { openAuth('login'); return; }
    openDialog('你的账户', [el('p', { className: 'dialog-intro' }, '文件和任务仅与你的账户关联，保存在当前部署的服务中。'), el('div', { className: 'dialog-note' }, `${state.user.name}\n${state.user.email}\n已保存 ${state.tasks.length} 个分析任务`), formError(), button('退出登录', 'logout', 'wide')]);
  }
  function openTaskDialog(rename = false) {
    if (!requireUser()) return;
    if (rename && !state.task) return;
    const title = input({ name: 'title', required: true, maxlength: '80', value: rename ? state.task.title : '', placeholder: '例如：第三季度销售分析' });
    const form = el('form', {}, el('p', { className: 'dialog-intro' }, rename ? '给任务一个容易找到的名字。' : '为这次探索命名，之后就可以导入数据。'), field('任务名称', title), formError(), el('button', { type: 'submit', className: 'button primary wide' }, rename ? '保存名称' : '创建任务'));
    form.addEventListener('submit', event => {
      event.preventDefault(); const value = title.value.trim(); if (!value) { title.setCustomValidity('请输入任务名称'); title.reportValidity(); return; }
      run(rename ? '正在保存任务名称…' : '正在创建分析任务…', async () => {
        const result = await api(rename ? `/tasks/${encodeURIComponent(state.task.id)}` : '/tasks', { method: rename ? 'PATCH' : 'POST', body: { title: value } });
        closeDialog(); state.tab = 'data'; setTask(result.task); await refreshTasks(); notify(rename ? '任务名称已更新。' : '任务已创建，可以导入数据了。');
      });
    });
    title.addEventListener('input', () => title.setCustomValidity(''));
    openDialog(rename ? '重命名任务' : '新建分析任务', form);
  }
  function openSettings() {
    if (!requireUser()) return;
    const configured = Boolean(state.model?.configured);
    const baseUrl = input({ name: 'baseUrl', type: 'url', required: true, maxlength: '2048', placeholder: 'https://你的模型服务地址/v1', value: state.model?.baseUrl || '', autocomplete: 'url' });
    const model = input({ name: 'model', required: true, maxlength: '200', placeholder: '输入服务商提供的模型名称', value: state.model?.model || '', autocomplete: 'off' });
    const key = input({ name: 'apiKey', type: 'password', required: true, maxlength: '4096', placeholder: configured ? '重新输入密钥以保存更改' : '输入你的 API Key', autocomplete: 'off', spellcheck: 'false' });
    const sendSample = input({ name: 'sendSample', type: 'checkbox', checked: Boolean(state.model?.sendSample) });
    const form = el('form', {}, el('p', { className: 'dialog-intro' }, '连接支持 Chat Completions 的兼容模型服务，让模型理解需求，再由本地数据工具完成计算。'), configured ? el('div', { className: 'configuration-status' }, el('span'), `已配置：${state.model.model}`) : null, field('接口地址 · Base URL', baseUrl, '填写公网 HTTPS 地址，可包含 /v1。'), field('模型名称', model), field('API Key', key), el('label', { className: 'check-field' }, sendSample, el('span', {}, '允许发送最多 5 行原始样本和 20 行处理结果，帮助模型理解数据。')), el('div', { className: 'dialog-note' }, '默认仅发送字段结构、统计摘要、汇总指标与图表。密钥仅保存在当前服务会话内存中，退出登录或服务重启后清除。模型调用可能产生费用。'), formError(), el('button', { type: 'submit', className: 'button primary wide' }, configured ? '保存新配置' : '保存并启用模型'));
    if (configured) {
      const test = el('button', { type: 'button', className: 'button', onclick: () => run('正在发送真实请求，测试模型连接…', async () => { const result = await api('/model/test', { method: 'POST', body: {} }); notify(result.message || '模型连接测试成功。'); }) }, '测试连接（真实调用）');
      const remove = el('button', { type: 'button', className: 'button danger', onclick: () => run('正在清除模型配置…', async () => { await api('/model', { method: 'DELETE' }); state.model = null; state.mode = 'local'; closeDialog(); renderAgent(); notify('模型配置与密钥已清除。'); }) }, '清除配置');
      form.append(el('div', { className: 'dialog-actions' }, test, remove), el('p', { className: 'mode-note' }, '连接测试使用已保存的配置发送一次最小请求，服务商可能收取调用费用。'));
    }
    form.addEventListener('submit', event => {
      event.preventDefault(); if (!form.reportValidity()) return;
      run('正在保存模型配置…', async () => {
        const payload = { baseUrl: baseUrl.value.trim(), model: model.value.trim(), apiKey: key.value.trim(), sendSample: sendSample.checked };
        key.value = '';
        const result = await api('/model', { method: 'POST', body: payload }); state.model = result.model; state.mode = 'model'; closeDialog(); renderAgent(); notify('模型配置已保存。发送分析需求即可开始，也可以在设置中测试连接。');
      });
    });
    openDialog('模型与 API Key', form);
  }
  function openImport() {
    if (!requireUser()) return;
    const fileInput = input({ type: 'file', accept: '.xlsx,.xls,.csv,.tsv,.json', 'aria-label': '选择要导入的 Excel、CSV、TSV 或 JSON 文件' });
    const zone = el('label', { className: 'dropzone' }, icon('upload'), el('strong', {}, '点击选择文件，或拖放到这里'), el('small', {}, '一份表格，就是探索的起点'), fileInput);
    const importFile = file => {
      if (!file || state.busy) return;
      if (!/\.(xlsx|xls|csv|tsv|json)$/i.test(file.name)) { $('#dialog-error').textContent = '请选择 Excel、CSV、TSV 或 JSON 文件。'; return; }
      if (file.size > 10 * 1024 * 1024) { $('#dialog-error').textContent = '文件超过 10 MB，请精简后重试。'; return; }
      if (!file.size) { $('#dialog-error').textContent = '这个文件为空，请选择包含数据的文件。'; return; }
      run('正在导入并识别数据字段…', async () => {
        const title = file.name.replace(/\.[^.]+$/, '').slice(0, 80);
        if (hasData()) { const created = await api('/tasks', { method: 'POST', body: { title } }); setTask(created.task); await refreshTasks(); }
        else await ensureTask(title);
        const data = await file.arrayBuffer();
        const result = await api(`/tasks/${encodeURIComponent(state.task.id)}/import?name=${encodeURIComponent(file.name)}`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: data });
        closeDialog(); state.tab = 'data'; setTask(result.task); await refreshTasks(); notify(`已导入 ${file.name}，共 ${format(result.task.dataset.rowCount)} 行。`);
      });
    };
    fileInput.addEventListener('change', () => { importFile(fileInput.files[0]); fileInput.value = ''; });
    zone.addEventListener('dragover', event => { event.preventDefault(); zone.classList.add('over'); });
    zone.addEventListener('dragleave', () => zone.classList.remove('over'));
    zone.addEventListener('drop', event => { event.preventDefault(); zone.classList.remove('over'); if (event.dataTransfer.files.length > 1) { $('#dialog-error').textContent = '每个任务一次导入一个文件，请选择单个文件。'; return; } importFile(event.dataTransfer.files[0]); });
    openDialog('把数据带进工作台', [el('p', { className: 'dialog-intro' }, state.task?.dataset ? '新文件将自动创建独立任务。当前数据与处理记录会继续保留。' : '支持 Excel 多工作表；导入后可选择工作表并检查数据字段。'), zone, el('div', { className: 'format-tags' }, ['XLSX', 'XLS', 'CSV', 'TSV', 'JSON'].map(text => el('span', {}, text))), el('p', { className: 'import-meta' }, '单文件最大 10 MB · 20,000 行 · 100 列'), formError(), el('hr', { className: 'separator' }), button('先用销售示例试一试', 'sample', 'wide')]);
  }
  function openFiles() {
    if (!requireUser()) return;
    const files = state.tasks.filter(task => task.filename);
    const list = el('div', { className: 'files-list' });
    for (const task of files) list.append(el('button', { type: 'button', className: 'file-list-button', dataset: { taskId: task.id, lock: '' } }, icon('table'), el('span', {}, el('strong', {}, task.filename), el('small', {}, `${task.title} · ${format(task.rowCount)} 行`)), icon('arrow')));
    openDialog('数据文件', [el('p', { className: 'dialog-intro' }, files.length ? '选择一个文件，返回对应的分析任务。' : '还没有导入文件。导入表格或使用销售示例，即可开始。'), list, formError(), el('div', { className: 'dialog-actions' }, button('导入新文件', 'import', 'primary', 'upload'))]);
  }
  function openTools() {
    if (!requireUser()) return;
    if (!hasData()) { notify('请先导入数据或载入销售示例。'); openImport(); return; }
    const columns = state.task.dataset.columns;
    const type = select([['group', '分组汇总'], ['deduplicate', '删除重复数据'], ['drop_missing', '删除缺失数据'], ['fill_missing', '填充缺失值'], ['sort', '排序'], ['filter', '筛选'], ['overview', '数据概览'], ['quality', '数据质量检查'], ['describe', '描述性统计']], 'group');
    const fields = el('div');
    const form = el('form', {}, el('p', { className: 'dialog-intro' }, '直接选择处理方式与字段，由本地工具计算。每次处理使用原始数据，结果另存为新版本。'), field('处理方式', type), fields, formError(), el('button', { type: 'submit', className: 'button primary wide' }, '执行数据处理'));
    let controls = {};
    function showFields() {
      fields.replaceChildren(); controls = {};
      const chosen = type.value;
      if (chosen === 'group') {
        const group = select(columns, columns.find(name => /区域|分类|类别|部门/.test(name)) || columns[0]);
        const aggregate = select([['sum', '求和'], ['mean', '平均值'], ['count', '计数'], ['min', '最小值'], ['max', '最大值']], 'sum');
        const numeric = state.task.dataset.profile?.fields.filter(item => ['number', 'numeric'].includes(item.type)).map(item => item.name) || [];
        const column = select(columns, numeric[0] || columns[columns.length - 1]);
        const columnField = field('计算字段', column);
        aggregate.addEventListener('change', () => { columnField.hidden = aggregate.value === 'count'; });
        fields.append(field('分组字段', group), el('div', { className: 'field-row' }, field('汇总方式', aggregate), columnField)); controls = { groupBy: group, aggregate, column };
      } else if (['deduplicate', 'drop_missing'].includes(chosen)) {
        const column = select([['', chosen === 'deduplicate' ? '整行完全相同' : '任意字段缺失'], ...columns.map(name => [name, name])], '');
        fields.append(field(chosen === 'deduplicate' ? '重复判断依据' : '缺失判断依据', column)); controls = { column };
      } else if (['fill_missing', 'sort', 'filter'].includes(chosen)) {
        const column = select(columns, columns[0]); fields.append(field('目标字段', column)); controls = { column };
        if (chosen === 'sort') { controls.order = select([['asc', '升序'], ['desc', '降序']], 'asc'); fields.append(field('排序方式', controls.order)); }
        else {
          if (chosen === 'filter') { controls.operator = select([['eq', '等于'], ['ne', '不等于'], ['gt', '大于'], ['gte', '大于或等于'], ['lt', '小于'], ['lte', '小于或等于'], ['contains', '包含文本']], 'eq'); fields.append(field('筛选条件', controls.operator)); }
          controls.value = input({ required: true, placeholder: chosen === 'fill_missing' ? '填入内容，例如：0 或 未知' : '输入要比较的内容', maxlength: '2000' });
          fields.append(field(chosen === 'fill_missing' ? '填充值' : '比较值', controls.value, '数字与 true / false 会按相应类型处理。'));
        }
      } else fields.append(el('div', { className: 'dialog-note' }, chosen === 'quality' ? '检查缺失单元格、重复数据与各字段完整度。' : chosen === 'describe' ? '计算数值字段的描述性统计，帮助理解数据分布。' : '汇总行列数量、字段类型和数据质量，了解这份数据。'));
    }
    type.addEventListener('change', showFields); showFields();
    form.addEventListener('submit', event => {
      event.preventDefault(); if (!form.reportValidity()) return;
      const operation = { type: type.value };
      for (const [name, node] of Object.entries(controls)) {
        if (name === 'column' && operation.type === 'group' && controls.aggregate.value === 'count') continue;
        if (name === 'column' && !node.value) continue;
        let value = node.value;
        if (name === 'value') {
          if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(value.trim()) && Number.isFinite(Number(value))) value = Number(value);
          else if (value === 'true' || value === 'false') value = value === 'true';
        }
        operation[name] = value;
      }
      const prompt = `使用数据工具：${type.options[type.selectedIndex].text}${operation.groupBy ? `，按「${operation.groupBy}」分组` : ''}${operation.column ? `，字段「${operation.column}」` : ''}`;
      analyze(prompt, operation);
    });
    openDialog('数据处理工具', form);
  }
  function openExport(source = state.tab === 'result' && (state.viewTask || state.task)?.result ? 'result' : 'original') {
    if (!requireUser()) return;
    if (!hasData()) { notify('请先导入数据。'); return; }
    const result = (state.viewTask || state.task)?.result;
    const sourceInput = select([['original', '原始数据'], ...(result ? [['result', state.viewRunId ? '当前查看的历史结果' : '最新处理结果']] : [])], source);
    const formats = [['xlsx', 'Excel 工作簿（.xlsx）'], ['csv', 'CSV 表格（.csv）'], ['json', 'JSON 数据（.json）']];
    const formatInput = select([...formats, ...(source === 'result' ? [['html', 'HTML 分析报告（.html）']] : [])], 'xlsx');
    sourceInput.addEventListener('change', () => {
      const previous = formatInput.value; formatInput.replaceChildren();
      const available = [...formats, ...(sourceInput.value === 'result' ? [['html', 'HTML 分析报告（.html）']] : [])];
      available.forEach(([value, text]) => formatInput.append(el('option', { value }, text)));
      formatInput.value = available.some(([value]) => value === previous) ? previous : 'xlsx';
    });
    const form = el('form', {}, el('p', { className: 'dialog-intro' }, '导出包含完整数据，不受网页前 100 行预览限制。'), field('导出内容', sourceInput), field('文件格式', formatInput), el('div', { className: 'dialog-note' }, 'Excel、CSV 和 JSON 用于继续处理数据；HTML 报告保存分析结论与结果，浏览器即可打开。'), formError(), el('button', { type: 'submit', className: 'button primary wide' }, icon('download'), '下载文件'));
    form.addEventListener('submit', event => {
      event.preventDefault();
      run('正在准备完整导出文件…', async () => {
        const params = new URLSearchParams({ format: formatInput.value, source: sourceInput.value });
        if (sourceInput.value === 'result' && state.viewRunId) params.set('runId', state.viewRunId);
        const response = await fetch(`/api/tasks/${encodeURIComponent(state.task.id)}/export?${params}`, { credentials: 'same-origin' });
        if (!response.ok) { const data = await response.json(); const error = new Error(data.error || '导出失败'); error.status = response.status; throw error; }
        const blob = await response.blob(); const url = URL.createObjectURL(blob);
        const title = state.task.title.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '_');
        const link = el('a', { href: url, download: `${title}_${sourceInput.value === 'original' ? '原始数据' : '处理结果'}.${formatInput.value}` });
        document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
        closeDialog(); notify('文件已准备好，浏览器已开始下载。');
      });
    });
    openDialog('导出数据与报告', form);
  }
  async function analyze(prompt, operation = null) {
    if (!requireUser()) return;
    if (!hasData()) { notify('请先导入数据或载入销售示例。'); openImport(); return; }
    if (!prompt.trim()) { $('#prompt').focus(); return; }
    if (!operation && state.mode === 'model' && !state.model?.configured) { openSettings(); return; }
    await run(operation || state.mode === 'local' ? '本地工具正在分析数据…' : '智能体正在理解需求并计算结果，请稍候…', async () => {
      const body = { prompt: prompt.trim(), mode: operation ? 'local' : state.mode };
      if (operation) body.operation = operation;
      const result = await api(`/tasks/${encodeURIComponent(state.task.id)}/analyze`, { method: 'POST', body });
      closeDialog(); state.tab = 'result'; setTask(result.task); $('#prompt').value = ''; $('#conversation').open = true; await refreshTasks(); notify('分析已完成，结果和处理步骤已保存。');
    });
  }
  async function loadSample() {
    if (!requireUser()) return;
    await run('正在载入销售示例数据…', async () => {
      if (hasData()) { const created = await api('/tasks', { method: 'POST', body: { title: '第三季度销售分析' } }); setTask(created.task); await refreshTasks(); }
      else await ensureTask('第三季度销售分析');
      const result = await api(`/tasks/${encodeURIComponent(state.task.id)}/sample`, { method: 'POST', body: {} });
      closeDialog(); state.tab = 'data'; setTask(result.task); await refreshTasks();
      $('#prompt').value = '按区域汇总销售额'; notify('已载入 12 条真实示例记录，可以开始分析。');
    });
  }
  async function loadTask(id) {
    await run('正在打开分析任务…', async () => { const result = await api(`/tasks/${encodeURIComponent(id)}`); closeDialog(); state.tab = 'data'; setTask(result.task); $('#prompt').value = ''; toggleSidebar(false); });
  }
  async function loadRun(id) {
    await run('正在读取历史结果…', async () => { const result = await api(`/tasks/${encodeURIComponent(state.task.id)}/runs/${encodeURIComponent(id)}`); state.viewTask = result.task; state.viewRunId = id; state.pages.result = 1; renderResult(); setTab('result'); });
  }
  async function logout() {
    await run('正在退出登录…', async () => {
      await api('/auth/logout', { method: 'POST', body: {} }); closeDialog(); state.user = null; state.model = null; state.tasks = []; state.task = null; state.viewTask = null; state.viewRunId = null; state.mode = 'local'; state.tab = 'data'; state.pages = { data: 1, result: 1 }; $('#prompt').value = ''; render(); notify('已退出登录，当前会话的模型密钥已清除。');
    });
  }
  function toggleSidebar(open) {
    $('#sidebar').classList.toggle('open', open); $('#sidebar').inert = mobileQuery.matches && !open;
    $('#sidebar-backdrop').hidden = !open; $('#menu-toggle').setAttribute('aria-expanded', String(open));
  }
  mobileQuery.addEventListener('change', () => toggleSidebar(false));
  toggleSidebar(false);
  const actions = {
    login: () => openAuth('login'), register: () => openAuth('register'), account: openAccount, logout,
    'new-task': () => openTaskDialog(), rename: () => openTaskDialog(true), settings: openSettings,
    import: openImport, files: openFiles, sample: loadSample, tools: openTools,
    export: () => openExport(), 'export-result': () => openExport('result'),
    overview: () => analyze('查看数据概览', { type: 'overview' }),
    'latest-result': () => { state.viewTask = null; state.viewRunId = null; state.pages.result = 1; renderResult(); updateBusy(); },
    workspace: () => { closeDialog(); toggleSidebar(false); window.scrollTo({ top: 0, behavior: 'smooth' }); }
  };
  document.addEventListener('click', event => {
    const target = event.target.closest('button'); if (!target || target.disabled) return;
    if (target.dataset.tab) { setTab(target.dataset.tab); return; }
    if (state.busy) return;
    if (target.dataset.prompt) { $('#prompt').value = target.dataset.prompt; $('#prompt').focus(); return; }
    if (target.dataset.taskId) { loadTask(target.dataset.taskId); return; }
    if (target.dataset.runId) { loadRun(target.dataset.runId); return; }
    const action = actions[target.dataset.action]; if (action) { toggleSidebar(false); action(); }
  });
  $('#chat-form').addEventListener('submit', event => { event.preventDefault(); analyze($('#prompt').value); });
  $('#prompt').addEventListener('keydown', event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); if (!state.busy) $('#chat-form').requestSubmit(); } });
  $('#analysis-mode').addEventListener('change', event => { state.mode = event.target.value; renderAgent(); });
  function changeSheet(sheet) {
    run('正在切换工作表…', async () => { const result = await api(`/tasks/${encodeURIComponent(state.task.id)}/sheet`, { method: 'POST', body: { sheet } }); closeDialog(); state.tab = 'data'; setTask(result.task); await refreshTasks(); notify(`已切换到工作表「${sheet}」，分析从该工作表的原始数据开始。`); }).finally(() => { $('#sheet-select').value = state.task?.dataset?.sheet || ''; });
  }
  $('#sheet-select').addEventListener('change', event => {
    const sheet = event.target.value;
    if (!state.task.runs.length && !state.task.result) { changeSheet(sheet); return; }
    $('#sheet-select').value = state.task.dataset.sheet;
    openDialog('切换工作表', [el('p', { className: 'dialog-intro' }, `切换到「${sheet}」会重新读取原文件，并清空本任务的对话和 ${state.task.runs.length} 条处理记录。请先导出需要保留的结果。`), el('div', { className: 'dialog-note warning' }, '其他任务不会受影响。如需保留当前分析，可以取消后将同一文件导入为新任务。'), formError(), el('div', { className: 'dialog-actions' }, el('button', { type: 'button', className: 'button', onclick: closeDialog }, '取消'), el('button', { type: 'button', className: 'button primary', onclick: () => changeSheet(sheet) }, '切换并清空分析'))]);
  });
  $('.tabs').addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault(); const tabs = ['data', 'result', 'history']; let index = tabs.indexOf(state.tab);
    if (event.key === 'Home') index = 0; else if (event.key === 'End') index = 2; else index = (index + (event.key === 'ArrowRight' ? 1 : -1) + 3) % 3;
    setTab(tabs[index], true);
  });
  $('#dialog-close').addEventListener('click', () => { if (!state.busy) closeDialog(); });
  dialog.addEventListener('cancel', event => { if (state.busy) event.preventDefault(); });
  dialog.addEventListener('close', () => { $('#dialog-body').replaceChildren(); });
  dialog.addEventListener('click', event => { if (event.target !== dialog || state.busy) return; const rect = dialog.getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) closeDialog(); });
  $('#menu-toggle').addEventListener('click', () => toggleSidebar(!$('#sidebar').classList.contains('open')));
  $('#sidebar-backdrop').addEventListener('click', () => toggleSidebar(false));
  document.addEventListener('keydown', event => { if (event.key === 'Escape' && !dialog.open) toggleSidebar(false); });

  async function initialize() {
    await run('正在载入工作空间…', async () => {
      const results = await Promise.allSettled([api('/session'), api('/sample')]);
      if (results[1].status === 'fulfilled') state.sample = results[1].value.table;
      if (results[0].status === 'rejected') throw results[0].reason;
      state.user = results[0].value.user; state.model = results[0].value.model;
      if (state.user) {
        await refreshTasks();
        if (state.tasks.length) { const result = await api(`/tasks/${encodeURIComponent(state.tasks[0].id)}`); state.task = result.task; }
      }
      if (results[1].status === 'rejected' && !state.user) notify('示例数据暂时无法载入，请刷新页面重试。', true);
      render();
    });
  }
  initialize();
})();
