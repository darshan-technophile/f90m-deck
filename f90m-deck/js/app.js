/* F90M Desk Deck - ES5-safe app logic (Gecko 48 / KaiOS 2.5, XMLHttpRequest only) */
(function () {
  'use strict';

  var STORAGE_SERVER = 'f90mdeck.serverUrl';
  var STORAGE_TAB = 'f90mdeck.activeTab';
  var TABS = ['stats', 'todo', 'gif'];
  var STATS_KEYS = ['cpu', 'ram', 'disk', 'uptime'];
  var PLACEHOLDER_SERVER = 'http://192.168.1.100:8080';
  var LOOPBACK_SERVER = 'http://127.0.0.1:8080';
  var STATS_INTERVAL_MS = 4000;
  var TODO_INTERVAL_MS = 3000;
  var GIF_INTERVAL_MS = 3000;
  var DISPLAY_INTERVAL_MS = 2000;
  var REQUEST_TIMEOUT_MS = 3500;
  var MAX_LOCAL_GIF_BYTES = 6 * 1024 * 1024;
  var EMPTY_GIF_TITLE = 'DROP A GIF ON PC';
  var EMPTY_GIF_SUB = 'Open the drop link above on your PC. The newest GIF appears here automatically.';

  var els = {};
  var state = {
    serverUrl: '',
    tab: 'gif',
    modalOpen: false,
    modalReturnEl: null,
    toastTimer: null,

    statsTimer: null,
    statsXhr: null,
    statsSeq: 0,
    statsBusy: false,
    statsLoaded: false,
    statsData: null,
    statsTime: 0,

    todoTimer: null,
    todoXhr: null,
    todoSeq: 0,
    todoBusy: false,
    todos: [],
    todoLoaded: false,
    todoError: '',

    displayTimer: null,
    displayXhr: null,
    displaySeq: 0,
    displayBusy: false,
    displayRev: null,
    displayPostBusy: false,
    displayPostNext: null,
    displayPostSeq: 0,
    displayPostXhr: null,
    applyingDisplay: false,
    fullscreen: false,
    fullStat: null,
    selectedStat: null,

    gifTimer: null,
    gifXhr: null,
    gifSeq: 0,
    gifBusy: false,
    gifForceQueued: false,
    gifLoadSeq: 0,
    gifHasImage: false,
    latest: null,
    seenToken: null,
    pendingToken: null,
    localMode: false,
    localUrl: null
  };

  /* ---------- Small helpers ---------- */

  function trimStr(value) {
    return String(value === null || typeof value === 'undefined' ? '' : value).replace(/^\s+|\s+$/g, '');
  }

  function storageGet(key) {
    try {
      return window.localStorage.getItem(key);
    } catch (e) {
      return null;
    }
  }

  function storageSet(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (e) {
      /* Storage can be unavailable in private / restricted contexts. */
    }
  }

  function pad2(n) {
    return n < 10 ? '0' + n : String(n);
  }

  function formatClock(date) {
    var d = date || new Date();
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }

  function toNumber(value) {
    var n = parseFloat(value);
    return isFinite(n) ? n : 0;
  }

  function clampPercent(value) {
    var n = toNumber(value);
    if (n < 0) { return 0; }
    if (n > 100) { return 100; }
    return n;
  }

  function formatUptime(seconds) {
    var total = Math.max(0, Math.floor(toNumber(seconds)));
    var days = Math.floor(total / 86400);
    var hours = Math.floor((total % 86400) / 3600);
    var mins = Math.floor((total % 3600) / 60);
    if (days > 0) { return days + 'd ' + hours + 'h'; }
    if (hours > 0) { return hours + 'h ' + mins + 'm'; }
    return mins + 'm';
  }

  function isTodoRow(el) {
    return !!(el && el.className && (' ' + el.className + ' ').indexOf(' todo-row ') !== -1);
  }

  function defaultServerForEnv() {
    var loc = window.location || {};
    var proto = loc.protocol || '';
    var host = loc.hostname || '';
    if (proto === 'http:' || proto === 'https:') {
      if (!host || host === 'localhost' || host === '127.0.0.1' || host === '::1') {
        return LOOPBACK_SERVER;
      }
      return 'http://' + host + ':8080';
    }
    if (proto === 'file:') {
      return LOOPBACK_SERVER;
    }
    return PLACEHOLDER_SERVER;
  }

  function normalizeServerUrl(raw) {
    var value = trimStr(raw);
    if (!value) {
      return { ok: false, error: 'Enter a server URL' };
    }
    if (value.indexOf('://') === -1) {
      value = 'http://' + value;
    }
    value = value.replace(/\/+$/, '');
    var m = /^(https?):\/\/([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::(\d{1,5}))?$/i.exec(value);
    if (!m) {
      return { ok: false, error: 'Use http://<ip>:<port> (no path)' };
    }
    var scheme = m[1].toLowerCase();
    var host = m[2].toLowerCase();
    var port = m[3] || '';
    if (host.indexOf('..') !== -1) {
      return { ok: false, error: 'Check the host name or IP' };
    }
    if (!port && scheme === 'http') {
      port = '8080';
    }
    if (port) {
      var portNum = parseInt(port, 10);
      if (!(portNum >= 1 && portNum <= 65535)) {
        return { ok: false, error: 'Port must be 1-65535' };
      }
      port = String(portNum);
    }
    return { ok: true, url: scheme + '://' + host + (port ? ':' + port : '') };
  }

  function loadInitialServer() {
    var fallback = defaultServerForEnv();
    var stored = storageGet(STORAGE_SERVER);
    var result = stored ? normalizeServerUrl(stored) : { ok: false };
    if (!result.ok) {
      result = normalizeServerUrl(fallback);
    }
    if (!result.ok) {
      result = { url: PLACEHOLDER_SERVER };
    }
    storageSet(STORAGE_SERVER, result.url);
    return result.url;
  }

  function saveServerUrl(url) {
    storageSet(STORAGE_SERVER, url);
  }

  function setConnection(kind, text) {
    els.conn.className = 'conn conn-' + kind;
    els.connText.textContent = text;
  }

  function showToast(message, isError) {
    if (state.toastTimer) {
      window.clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    els.toast.textContent = message;
    els.toast.className = 'toast' + (isError ? ' error' : '');
    els.toast.hidden = false;
    state.toastTimer = window.setTimeout(function () {
      els.toast.hidden = true;
      state.toastTimer = null;
    }, isError ? 2400 : 1800);
  }

  function hideToast() {
    if (state.toastTimer) {
      window.clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    els.toast.hidden = true;
  }

  function apiErrorMessage(err, status, data) {
    if (err === 'http') {
      if (data && data.error) {
        return String(data.error).toUpperCase();
      }
      return 'HTTP ' + status;
    }
    if (err === 'timeout') { return 'TIMEOUT'; }
    if (err === 'badjson' || err === 'baddata') { return 'BAD RESPONSE'; }
    if (err === 'badurl') { return 'BAD SERVER URL'; }
    return 'SERVER UNREACHABLE';
  }

  function request(method, path, body, timeoutMs, callback) {
    var xhr = new XMLHttpRequest();
    var finished = false;
    function finish(err, status, data) {
      if (finished) { return; }
      finished = true;
      callback(err, status, data);
    }
    try {
      xhr.open(method, state.serverUrl + path, true);
    } catch (e) {
      window.setTimeout(function () { finish('badurl', 0, null); }, 0);
      return xhr;
    }
    try {
      xhr.timeout = timeoutMs || REQUEST_TIMEOUT_MS;
      xhr.setRequestHeader('Accept', 'application/json');
      if (method !== 'GET') {
        xhr.setRequestHeader('Content-Type', 'application/json');
      }
    } catch (e2) { /* ignore header issues on unusual runtimes */ }
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) { return; }
      var data = null;
      var hasText = !!xhr.responseText;
      if (hasText) {
        try {
          data = JSON.parse(xhr.responseText);
        } catch (e) {
          data = null;
        }
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        if (hasText && data === null) {
          finish('badjson', xhr.status, null);
        } else {
          finish(null, xhr.status, data);
        }
      } else if (xhr.status > 0) {
        finish('http', xhr.status, data);
      } else {
        finish('network', 0, null);
      }
    };
    xhr.onerror = function () { finish('network', 0, null); };
    xhr.ontimeout = function () { finish('timeout', 0, null); };
    xhr.onabort = function () { finish('aborted', 0, null); };
    try {
      xhr.send((body === null || typeof body === 'undefined') ? null : JSON.stringify(body));
    } catch (e3) {
      finish('network', 0, null);
    }
    return xhr;
  }

  function safeAbort(xhr) {
    if (xhr) {
      try { xhr.abort(); } catch (e) { /* already finished */ }
    }
  }

  /* ---------- Stats view ---------- */

  function setStatsTag(text, cls) {
    els.statsState.className = 'live-tag' + (cls ? ' ' + cls : '');
    els.statsStateText.textContent = text;
  }

  function resetStatsView() {
    state.statsData = null;
    state.statsLoaded = false;
    state.statsTime = 0;
    els.statCpu.textContent = '--';
    els.statRam.textContent = '--';
    els.statDisk.textContent = '--';
    els.statUptime.textContent = '--';
    els.statUptimeSub.textContent = 'no sample yet';
    els.subCpu.textContent = '';
    els.subRam.textContent = '';
    els.subDisk.textContent = '';
    els.barCpu.style.width = '0%';
    els.barRam.style.width = '0%';
    els.barDisk.style.width = '0%';
    els.statsHost.textContent = 'waiting for server';
    els.statsFoot.textContent = 'Press ENTER or SYNC to poll now';
    setStatsTag('IDLE', '');
  }

  function renderStats(data) {
    var cpu = clampPercent(data.cpu);
    var ram = clampPercent(data.ram);
    var disk = clampPercent(data.disk);
    var uptime = toNumber(data.uptime);
    state.statsData = data;
    state.statsLoaded = true;
    state.statsTime = Date.now();
    els.statCpu.textContent = String(Math.round(cpu));
    els.statRam.textContent = String(Math.round(ram));
    els.statDisk.textContent = String(Math.round(disk));
    els.statUptime.textContent = formatUptime(uptime);
    els.statUptimeSub.textContent = 'since boot';
    var stamp = 'updated ' + formatClock(new Date());
    els.subCpu.textContent = stamp;
    els.subRam.textContent = stamp;
    els.subDisk.textContent = stamp;
    els.barCpu.style.width = cpu + '%';
    els.barRam.style.width = ram + '%';
    els.barDisk.style.width = disk + '%';
    els.statsHost.textContent = data.hostname ? String(data.hostname) : 'PC';
    els.statsFoot.textContent = 'Updated ' + formatClock(new Date()) + ' - ENTER refresh';
  }

  function loadStats(manual) {
    if (state.statsBusy) {
      if (manual) { showToast('STATS SYNC IN PROGRESS'); }
      return;
    }
    state.statsBusy = true;
    state.statsSeq += 1;
    var seq = state.statsSeq;
    setStatsTag('SYNC', '');
    state.statsXhr = request('GET', '/api/stats', null, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.statsSeq) { return; }
      state.statsBusy = false;
      state.statsXhr = null;
      if (!err && (!data || typeof data !== 'object')) { err = 'baddata'; }
      if (err) {
        var msg = apiErrorMessage(err, status, data);
        setConnection('err', 'OFFLINE');
        setStatsTag('OFFLINE', 'err');
        if (!state.statsLoaded) {
          els.statsHost.textContent = 'server unreachable';
          els.statsFoot.textContent = msg + ' - ENTER to retry';
        } else {
          els.statsFoot.textContent = 'STALE ' + formatClock(new Date(state.statsTime)) + ' - ' + msg;
        }
        if (manual) { showToast('STATS: ' + msg, true); }
        return;
      }
      setConnection('ok', 'ONLINE');
      renderStats(data);
      setStatsTag('LIVE', 'ok');
    });
  }

  function stopStatsPolling() {
    if (state.statsTimer) {
      window.clearInterval(state.statsTimer);
      state.statsTimer = null;
    }
    state.statsSeq += 1;
    safeAbort(state.statsXhr);
    state.statsXhr = null;
    state.statsBusy = false;
  }

  function startStatsPolling() {
    stopStatsPolling();
    if (state.tab !== 'stats') { return; }
    state.statsTimer = window.setInterval(function () {
      if (state.tab === 'stats' && !state.modalOpen) {
        loadStats(false);
      }
    }, STATS_INTERVAL_MS);
    loadStats(false);
  }

  /* ---------- Todo view ---------- */

  function setTodoState(text, cls) {
    els.todoState.className = 'tiny-state' + (cls ? ' ' + cls : '');
    els.todoState.textContent = text;
  }

  function normalizeItems(items) {
    var out = [];
    if (!(items instanceof Array)) { return out; }
    for (var i = 0; i < items.length; i += 1) {
      var it = items[i];
      if (!it || typeof it !== 'object') { continue; }
      var id = it.id === null || typeof it.id === 'undefined' ? '' : String(it.id);
      if (!id) { continue; }
      out.push({
        id: id,
        text: it.text === null || typeof it.text === 'undefined' ? '' : String(it.text),
        done: !!it.done
      });
    }
    return out;
  }

  function getTodoRows() {
    return els.todoList.querySelectorAll('.todo-row');
  }

  function findTodoRow(id) {
    var rows = getTodoRows();
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i].getAttribute('data-id') === id) { return rows[i]; }
    }
    return null;
  }

  function ensureVisible(container, item) {
    var top = item.offsetTop;
    var bottom = top + item.offsetHeight;
    if (top < container.scrollTop) {
      container.scrollTop = Math.max(0, top - 2);
    } else if (bottom > container.scrollTop + container.clientHeight) {
      container.scrollTop = bottom - container.clientHeight + 4;
    }
  }

  function updateTodoCount() {
    var done = 0;
    for (var i = 0; i < state.todos.length; i += 1) {
      if (state.todos[i].done) { done += 1; }
    }
    els.todoCount.textContent = (state.todos.length - done) + ' OPEN / ' + state.todos.length + ' TOTAL';
  }

  function renderTodos() {
    updateTodoCount();
    while (els.todoList.firstChild) {
      els.todoList.removeChild(els.todoList.firstChild);
    }
    if (!state.todos.length) {
      var empty = document.createElement('div');
      empty.className = 'todo-empty';
      var title = document.createElement('div');
      title.className = 'empty-title';
      var sub = document.createElement('div');
      sub.className = 'empty-sub';
      if (state.todoError) {
        title.textContent = 'SERVER OFFLINE';
        sub.textContent = 'Could not load todos. Press SYNC to retry.';
      } else if (!state.todoLoaded) {
        title.textContent = 'LOADING';
        sub.textContent = 'Fetching your list from the server...';
      } else {
        title.textContent = 'ALL CLEAR';
        sub.textContent = 'Press ENTER to add a task. Type it, then press ENTER.';
      }
      empty.appendChild(title);
      empty.appendChild(sub);
      els.todoList.appendChild(empty);
      return;
    }
    var frag = document.createDocumentFragment();
    for (var i = 0; i < state.todos.length; i += 1) {
      var item = state.todos[i];
      var row = document.createElement('button');
      row.type = 'button';
      row.className = 'todo-row' + (item.done ? ' done' : '');
      row.setAttribute('data-id', item.id);
      var box = document.createElement('span');
      box.className = 'box';
      box.setAttribute('aria-hidden', 'true');
      var txt = document.createElement('span');
      txt.className = 'txt';
      txt.textContent = item.text;
      row.appendChild(box);
      row.appendChild(txt);
      row.onclick = (function (id) {
        return function () { toggleTodo(id); };
      })(item.id);
      row.onfocus = (function (el) {
        return function () { onTodoRowFocus(el); };
      })(row);
      frag.appendChild(row);
    }
    els.todoList.appendChild(frag);
  }

  function onTodoRowFocus(row) {
    var rows = getTodoRows();
    for (var i = 0; i < rows.length; i += 1) {
      rows[i].className = 'todo-row' + ((' ' + rows[i].className + ' ').indexOf(' done ') !== -1 ? ' done' : '');
    }
    row.className = row.className + ' focused';
    ensureVisible(els.todoList, row);
    syncSoftkeys();
  }

  function focusTodoRow(row) {
    if (!row) { return; }
    try { row.focus(); } catch (e) { /* ignore */ }
    onTodoRowFocus(row);
  }

  function getFocusedTodoId() {
    var active = document.activeElement;
    return isTodoRow(active) ? active.getAttribute('data-id') : null;
  }

  function ensureTodoFocus(preferredId) {
    if (state.tab !== 'todo' || state.modalOpen) { return; }
    var active = document.activeElement;
    if (preferredId) {
      var target = findTodoRow(preferredId);
      if (target) {
        focusTodoRow(target);
        return;
      }
    }
    if (active === els.todoInput) {
      syncSoftkeys();
      return;
    }
    if (isTodoRow(active) && els.todoList.contains(active)) {
      syncSoftkeys();
      return;
    }
    var rows = getTodoRows();
    if (rows.length) {
      focusTodoRow(rows[0]);
    } else {
      syncSoftkeys();
    }
  }

  function todoSignature(items) {
    var parts = [];
    for (var i = 0; i < items.length; i += 1) {
      parts.push(items[i].id + '\u0001' + (items[i].done ? '1' : '0') + '\u0001' + items[i].text);
    }
    return parts.join('\u0002');
  }

  function stopTodoPolling() {
    if (state.todoTimer) {
      window.clearInterval(state.todoTimer);
      state.todoTimer = null;
    }
    state.todoSeq += 1;
    safeAbort(state.todoXhr);
    state.todoXhr = null;
    state.todoBusy = false;
  }

  function startTodoPolling() {
    stopTodoPolling();
    if (state.tab !== 'todo') { return; }
    state.todoTimer = window.setInterval(function () {
      if (state.tab === 'todo' && !state.modalOpen && !state.todoBusy) {
        loadTodos({ manual: false, silent: true });
      }
    }, TODO_INTERVAL_MS);
    loadTodos({ manual: false });
  }

  function loadTodos(options) {
    var opts = options || {};
    var silent = !!opts.silent;
    if (state.todoBusy) {
      if (opts.manual) { showToast('TODO SYNC IN PROGRESS'); }
      return;
    }
    state.todoBusy = true;
    state.todoSeq += 1;
    var seq = state.todoSeq;
    state.todoError = '';
    if (!silent) { setTodoState('SYNCING', ''); }
    state.todoXhr = request('GET', '/api/todos', null, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.todoSeq) { return; }
      state.todoBusy = false;
      state.todoXhr = null;
      if (!err && (!data || !(data.items instanceof Array))) { err = 'baddata'; }
      if (err) {
        state.todoError = apiErrorMessage(err, status, data);
        setConnection('err', 'OFFLINE');
        if (!silent || !state.todos.length) { renderTodos(); }
        setTodoState('OFFLINE', 'err');
        if (opts.manual) { showToast('TODO: ' + state.todoError, true); }
        syncSoftkeys();
        return;
      }
      var keepId = getFocusedTodoId();
      var next = normalizeItems(data.items);
      var changed = !state.todoLoaded || todoSignature(next) !== todoSignature(state.todos);
      state.todos = next;
      state.todoLoaded = true;
      state.todoError = '';
      setConnection('ok', 'ONLINE');
      if (changed || !silent) {
        renderTodos();
        if (state.tab === 'todo') { ensureTodoFocus(keepId); }
        setTodoState('SYNCED ' + formatClock(new Date()), 'ok');
      } else if (els.todoState.textContent === 'OFFLINE') {
        setTodoState('SYNCED ' + formatClock(new Date()), 'ok');
      }
      syncSoftkeys();
    });
  }

  function moveTodoFocus(delta) {
    if (state.tab !== 'todo') { return; }
    var rows = getTodoRows();
    var active = document.activeElement;
    if (active === els.todoInput) {
      if (!rows.length) {
        els.todoInput.blur();
        syncSoftkeys();
        return;
      }
      focusTodoRow(delta > 0 ? rows[0] : rows[rows.length - 1]);
      return;
    }
    var idx = -1;
    for (var i = 0; i < rows.length; i += 1) {
      if (rows[i] === active) { idx = i; break; }
    }
    if (idx === -1) {
      if (rows.length) {
        focusTodoRow(delta > 0 ? rows[0] : rows[rows.length - 1]);
      } else {
        els.todoInput.focus();
        syncSoftkeys();
      }
      return;
    }
    if (idx === 0 && delta < 0) {
      els.todoInput.focus();
      try { els.todoInput.setSelectionRange(els.todoInput.value.length, els.todoInput.value.length); } catch (e) { /* ignore */ }
      syncSoftkeys();
      return;
    }
    focusTodoRow(rows[(idx + delta + rows.length) % rows.length]);
  }

  function addTodo() {
    var text = trimStr(els.todoInput.value);
    if (!text) {
      showToast('TYPE A TASK FIRST', true);
      if (state.tab === 'todo' && !state.modalOpen) {
        els.todoInput.focus();
        syncSoftkeys();
      }
      return;
    }
    if (state.todoBusy) {
      showToast('TODO SYNC IN PROGRESS');
      return;
    }
    state.todoBusy = true;
    state.todoSeq += 1;
    var seq = state.todoSeq;
    setTodoState('SAVING', '');
    els.todoInput.blur(); /* blur immediately on submit, per keypad UX */
    state.todoXhr = request('POST', '/api/todos', { text: text }, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.todoSeq) { return; }
      state.todoBusy = false;
      state.todoXhr = null;
      if (!err && (!data || !(data.items instanceof Array))) { err = 'baddata'; }
      if (err) {
        state.todoError = apiErrorMessage(err, status, data);
        setConnection('err', 'OFFLINE');
        setTodoState('ADD FAILED', 'err');
        showToast('ADD FAILED: ' + state.todoError, true);
        updateTodoCount();
        syncSoftkeys();
        return;
      }
      els.todoInput.value = '';
      state.todos = normalizeItems(data.items);
      state.todoLoaded = true;
      state.todoError = '';
      setConnection('ok', 'ONLINE');
      renderTodos();
      setTodoState('ADDED ' + formatClock(new Date()), 'ok');
      var newId = (data.item && data.item.id) ? String(data.item.id) : (state.todos.length ? state.todos[0].id : null);
      if (state.tab === 'todo') {
        ensureTodoFocus(newId);
      }
      syncSoftkeys();
    });
  }

  function toggleTodo(id) {
    if (!id) { return; }
    if (state.todoBusy) {
      showToast('TODO SYNC IN PROGRESS');
      return;
    }
    state.todoBusy = true;
    state.todoSeq += 1;
    var seq = state.todoSeq;
    setTodoState('SAVING', '');
    state.todoXhr = request('POST', '/api/todos/toggle', { id: id }, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.todoSeq) { return; }
      state.todoBusy = false;
      state.todoXhr = null;
      if (!err && (!data || !(data.items instanceof Array))) { err = 'baddata'; }
      if (err) {
        state.todoError = apiErrorMessage(err, status, data);
        setConnection('err', 'OFFLINE');
        setTodoState('TOGGLE FAILED', 'err');
        showToast('TOGGLE FAILED: ' + state.todoError, true);
        syncSoftkeys();
        return;
      }
      state.todos = normalizeItems(data.items);
      state.todoLoaded = true;
      state.todoError = '';
      setConnection('ok', 'ONLINE');
      renderTodos();
      setTodoState('UPDATED ' + formatClock(new Date()), 'ok');
      if (state.tab === 'todo') {
        ensureTodoFocus(id);
      }
      syncSoftkeys();
    });
  }

  /* ---------- GIF Drop view ---------- */

  function setGifStatus(text, cls) {
    els.gifStatus.className = 'state-badge' + (cls ? ' ' + cls : '');
    els.gifStatus.textContent = text;
  }

  function setGifName(name) {
    var value = name ? String(name) : 'NO GIF YET';
    els.gifName.textContent = value;
    els.gifName.title = value;
  }

  function setGifEmptyText(title, sub) {
    els.gifEmptyTitle.textContent = title;
    els.gifEmptySub.textContent = sub;
  }

  function showGifPlaceholder(title, sub, statusText, statusCls) {
    state.gifHasImage = false;
    els.gifImg.hidden = true;
    setGifEmptyText(title, sub);
    els.gifEmpty.hidden = false;
    if (statusText) { setGifStatus(statusText, statusCls || ''); }
  }

  function updateDropLink() {
    var dropUrl = state.serverUrl + '/';
    els.dropLink.href = dropUrl;
    els.dropLink.textContent = dropUrl;
  }

  function blurLocalButton() {
    els.localBtn.className = 'local-btn';
    if (document.activeElement === els.localBtn) {
      try { els.localBtn.blur(); } catch (e) { /* ignore */ }
    }
  }

  function setGifLocalFocus(on) {
    if (on) {
      els.localBtn.className = 'local-btn focused';
      try { els.localBtn.focus(); } catch (e) { /* ignore */ }
    } else {
      blurLocalButton();
    }
    syncSoftkeys();
  }

  function revokeLocalUrl() {
    if (state.localUrl) {
      var U = window.URL || window.webkitURL;
      if (U && U.revokeObjectURL) {
        try { U.revokeObjectURL(state.localUrl); } catch (e) { /* ignore */ }
      }
      state.localUrl = null;
    }
  }

  function clearLocalPreview() {
    revokeLocalUrl();
    state.localMode = false;
    state.pendingToken = null;
    blurLocalButton();
  }

  function loadServerGif(meta) {
    if (state.localMode) {
      clearLocalPreview();
    }
    state.pendingToken = null;
    state.latest = meta;
    state.seenToken = meta.token;
    state.gifLoadSeq += 1;
    var loadId = state.gifLoadSeq;
    var src = state.serverUrl + '/latest.gif?token=' + encodeURIComponent(meta.token);
    setGifStatus('LOADING', 'warn');
    setGifName(meta.name ? String(meta.name) : 'latest.gif');
    els.gifImg.onload = function () {
      if (loadId !== state.gifLoadSeq) { return; }
      state.gifHasImage = true;
      state.gifLoadSeq += 1;
      els.gifImg.hidden = false;
      els.gifEmpty.hidden = true;
      setGifStatus('LIVE', 'live');
      setConnection('ok', 'ONLINE');
      syncSoftkeys();
    };
    els.gifImg.onerror = function () {
      if (loadId !== state.gifLoadSeq) { return; }
      state.gifLoadSeq += 1;
      els.gifImg.onload = null;
      els.gifImg.onerror = null;
      els.gifImg.removeAttribute('src');
      showGifPlaceholder('GIF UNAVAILABLE', 'Metadata arrived, but the GIF could not be decoded. Try a smaller file.', 'LOAD ERR', 'err');
      setConnection('err', 'OFFLINE');
      syncSoftkeys();
    };
    els.gifImg.src = src;
  }

  function applyLatest(meta, force) {
    var exists = !!(meta && meta.exists && meta.token);
    if (!exists) {
      state.latest = meta || null;
      if (state.localMode) {
        if (force) {
          clearLocalPreview();
          state.seenToken = null;
          state.gifLoadSeq += 1;
          els.gifImg.onload = null;
          els.gifImg.onerror = null;
          els.gifImg.removeAttribute('src');
          setGifEmptyText(EMPTY_GIF_TITLE, EMPTY_GIF_SUB);
          showGifPlaceholder(EMPTY_GIF_TITLE, EMPTY_GIF_SUB, 'WAITING', '');
          setGifName('NO GIF YET');
          setGifLocalFocus(false);
        }
        return;
      }
      state.seenToken = null;
      state.pendingToken = null;
      state.gifLoadSeq += 1;
      els.gifImg.onload = null;
      els.gifImg.onerror = null;
      els.gifImg.removeAttribute('src');
      showGifPlaceholder(EMPTY_GIF_TITLE, EMPTY_GIF_SUB, 'WAITING', '');
      setGifName('NO GIF YET');
      return;
    }

    state.latest = meta;
    if (state.localMode) {
      if (force) {
        loadServerGif(meta);
      } else if (meta.token !== state.seenToken) {
        state.pendingToken = meta.token;
        setGifStatus('NEW ON PC', 'warn');
      }
      return;
    }
    if (!force && meta.token === state.seenToken && state.gifHasImage) {
      setGifStatus('LIVE', 'live');
      setGifName(meta.name ? String(meta.name) : 'latest.gif');
      return;
    }
    loadServerGif(meta);
  }

  function loadLatest(force, manual) {
    if (state.gifBusy) {
      if (force) { state.gifForceQueued = true; }
      if (manual) { showToast('GIF SYNC IN PROGRESS'); }
      return;
    }
    state.gifBusy = true;
    state.gifForceQueued = false;
    state.gifSeq += 1;
    var seq = state.gifSeq;
    if (force) {
      setGifStatus('SYNCING', 'warn');
    }
    state.gifXhr = request('GET', '/api/latest', null, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.gifSeq) { return; }
      state.gifBusy = false;
      state.gifXhr = null;
      var queued = state.gifForceQueued;
      state.gifForceQueued = false;
      if (!err && (!data || typeof data !== 'object')) { err = 'baddata'; }
      if (err) {
        var msg = apiErrorMessage(err, status, data);
        setConnection('err', 'OFFLINE');
        if (state.localMode) {
          /* Keep the local preview; poll again later. */
        } else if (state.gifHasImage) {
          setGifStatus('STALE', 'err');
        } else {
          showGifPlaceholder('SERVER OFFLINE', 'Cannot reach ' + state.serverUrl + '. Press SYNC to retry.', 'OFFLINE', 'err');
        }
        if (manual) { showToast('GIF: ' + msg, true); }
        if (queued) { loadLatest(true, false); }
        return;
      }
      setConnection('ok', 'ONLINE');
      applyLatest(data, force);
      if (queued) { loadLatest(true, false); }
    });
  }

  function startGifPolling() {
    stopGifPolling();
    updateDropLink();
    if (state.tab !== 'gif') { return; }
    state.gifTimer = window.setInterval(function () {
      if (state.tab === 'gif' && !state.modalOpen) {
        loadLatest(false, false);
      }
    }, GIF_INTERVAL_MS);
    loadLatest(false, false);
  }

  function stopGifPolling() {
    if (state.gifTimer) {
      window.clearInterval(state.gifTimer);
      state.gifTimer = null;
    }
    state.gifSeq += 1;
    safeAbort(state.gifXhr);
    state.gifXhr = null;
    state.gifBusy = false;
    state.gifForceQueued = false;
  }

  function openLocalPicker() {
    try {
      els.localInput.click();
    } catch (e) {
      showToast('FILE PICKER UNAVAILABLE', true);
    }
  }

  function onLocalFileChange() {
    var file = (els.localInput.files && els.localInput.files[0]) ? els.localInput.files[0] : null;
    if (!file) {
      syncSoftkeys();
      return;
    }
    var name = file.name ? String(file.name) : 'local.gif';
    var isGif = (file.type === 'image/gif') || /\.gif$/i.test(name);
    if (!isGif) {
      els.localInput.value = '';
      showToast('PICK A .GIF FILE', true);
      return;
    }
    if (typeof file.size === 'number' && file.size > MAX_LOCAL_GIF_BYTES) {
      els.localInput.value = '';
      showToast('GIF TOO LARGE (MAX 6 MB)', true);
      return;
    }
    var U = window.URL || window.webkitURL;
    if (!U || !U.createObjectURL) {
      els.localInput.value = '';
      showToast('LOCAL PREVIEW UNSUPPORTED', true);
      return;
    }
    var localUrl;
    try {
      localUrl = U.createObjectURL(file);
    } catch (e) {
      els.localInput.value = '';
      showToast('CANNOT OPEN LOCAL GIF', true);
      return;
    }
    revokeLocalUrl();
    state.localUrl = localUrl;
    state.localMode = true;
    state.pendingToken = null;
    /* Treat the token currently on screen as seen so a local pick does not flag it as new. */
    state.seenToken = (state.latest && state.latest.token) ? state.latest.token : null;
    state.gifLoadSeq += 1;
    var loadId = state.gifLoadSeq;
    setGifStatus('LOADING', 'warn');
    setGifName(name);
    blurLocalButton();
    els.gifImg.onload = function () {
      if (loadId !== state.gifLoadSeq) { return; }
      state.gifHasImage = true;
      state.gifLoadSeq += 1;
      els.gifImg.hidden = false;
      els.gifEmpty.hidden = true;
      setGifStatus('LOCAL', 'live');
      syncSoftkeys();
    };
    els.gifImg.onerror = function () {
      if (loadId !== state.gifLoadSeq) { return; }
      state.gifLoadSeq += 1;
      state.localMode = false;
      revokeLocalUrl();
      els.gifImg.onload = null;
      els.gifImg.onerror = null;
      els.gifImg.removeAttribute('src');
      showGifPlaceholder('LOCAL GIF FAILED', 'Could not decode this GIF on the phone. Try a smaller or simpler file.', 'LOCAL ERR', 'err');
      syncSoftkeys();
    };
    els.gifImg.src = localUrl;
    els.localInput.value = '';
    syncSoftkeys();
  }

  /* ---------- Server URL dialog ---------- */

  function openUrlModal() {
    if (state.modalOpen) { return; }
    state.modalReturnEl = document.activeElement || null;
    if (document.activeElement && document.activeElement.blur) {
      try { document.activeElement.blur(); } catch (e) { /* ignore */ }
    }
    hideToast();
    state.modalOpen = true;
    els.urlInput.value = state.serverUrl;
    els.urlError.textContent = '';
    els.modal.className = 'modal';
    try {
      els.urlInput.focus();
      els.urlInput.select();
    } catch (e2) { /* ignore */ }
    syncSoftkeys();
  }

  function closeUrlModal() {
    if (!state.modalOpen) { return; }
    state.modalOpen = false;
    els.modal.className = 'modal hidden';
    els.urlError.textContent = '';
    try { els.urlInput.blur(); } catch (e) { /* ignore */ }
    var returnEl = state.modalReturnEl;
    state.modalReturnEl = null;
    if (returnEl === els.localBtn && state.tab === 'gif') {
      setGifLocalFocus(true);
      return;
    }
    if (returnEl === els.todoInput && state.tab === 'todo') {
      try {
        returnEl.focus();
        var len = returnEl.value.length;
        returnEl.setSelectionRange(len, len);
      } catch (e2) { /* ignore */ }
      syncSoftkeys();
      return;
    }
    if (isTodoRow(returnEl) && state.tab === 'todo' && els.todoList.contains(returnEl)) {
      try { returnEl.focus(); } catch (e3) { /* ignore */ }
      syncSoftkeys();
      return;
    }
    if (state.tab === 'todo') {
      ensureTodoFocus(null);
    }
    syncSoftkeys();
  }

  function updateServerUi() {
    els.serverUrl.textContent = state.serverUrl;
    els.serverRow.title = state.serverUrl + ' - click or press SoftLeft to change';
    updateDropLink();
  }

  function resetForNewServer() {
    stopStatsPolling();
    stopGifPolling();
    stopTodoPolling();
    stopDisplayPolling();
    state.displayRev = null;

    resetStatsView();
    state.todos = [];
    state.todoLoaded = false;
    state.todoError = '';
    renderTodos();
    setTodoState('READY', '');

    clearLocalPreview();
    state.latest = null;
    state.seenToken = null;
    state.pendingToken = null;
    state.gifForceQueued = false;
    state.gifLoadSeq += 1;
    els.gifImg.onload = null;
    els.gifImg.onerror = null;
    els.gifImg.removeAttribute('src');
    showGifPlaceholder(EMPTY_GIF_TITLE, EMPTY_GIF_SUB, 'IDLE', '');
    setGifName('NO GIF YET');

    setConnection('idle', 'LAN');
    updateServerUi();
    syncSoftkeys();
  }

  function submitUrlModal() {
    var result = normalizeServerUrl(els.urlInput.value);
    if (!result.ok) {
      els.urlError.textContent = result.error;
      try {
        els.urlInput.focus();
        els.urlInput.select();
      } catch (e) { /* ignore */ }
      return;
    }
    var changed = result.url !== state.serverUrl;
    state.serverUrl = result.url;
    saveServerUrl(state.serverUrl);
    state.modalOpen = false;
    state.modalReturnEl = null;
    els.modal.className = 'modal hidden';
    els.urlError.textContent = '';
    try { els.urlInput.blur(); } catch (e2) { /* ignore */ }
    updateServerUi();
    if (changed) {
      resetForNewServer();
    }
    reloadActiveTab();
    showToast(changed ? 'SERVER SAVED' : 'SERVER UNCHANGED');
  }

  /* ---------- Display state: landscape fullscreen + server sync ---------- */

  function statLabel(stat) {
    if (stat === 'cpu') { return 'CPU'; }
    if (stat === 'ram') { return 'RAM'; }
    if (stat === 'disk') { return 'DISK'; }
    if (stat === 'uptime') { return 'UPTIME'; }
    return String(stat || '').toUpperCase();
  }

  function blurActiveElement() {
    var active = document.activeElement;
    if (active && active !== document.body && active.blur) {
      try { active.blur(); } catch (e) { /* ignore */ }
    }
  }

  function currentDisplayState() {
    if (state.fullscreen) {
      return {
        mode: 'fullscreen',
        view: state.tab,
        stat: state.tab === 'stats' ? (state.fullStat || null) : null
      };
    }
    return { mode: 'normal', view: null, stat: null };
  }

  function displayMatches(target) {
    var cur = currentDisplayState();
    if (!target || cur.mode !== target.mode) { return false; }
    if (cur.mode === 'normal') { return true; }
    return cur.view === target.view && cur.stat === (target.stat || null);
  }

  function normalizeDisplay(data) {
    if (!data || typeof data !== 'object') { return null; }
    var mode = String(data.mode || '').toLowerCase();
    var target;
    if (mode === 'fullscreen') {
      var view = String(data.view || '').toLowerCase();
      if (TABS.indexOf(view) === -1) { return null; }
      var stat = null;
      if (view === 'stats' && data.stat) {
        stat = String(data.stat).toLowerCase();
        if (STATS_KEYS.indexOf(stat) === -1) { return null; }
      }
      target = { mode: 'fullscreen', view: view, stat: stat };
    } else if (mode === 'normal') {
      target = { mode: 'normal', view: null, stat: null };
    } else {
      return null;
    }
    return {
      mode: target.mode,
      view: target.view,
      stat: target.stat,
      rev: Math.max(0, Math.floor(toNumber(data.rev))),
      updated_at: data.updated_at ? String(data.updated_at) : ''
    };
  }

  function displaySummary(target) {
    if (!target || target.mode !== 'fullscreen') { return 'NORMAL'; }
    if (target.view === 'stats') {
      return target.stat ? ('FULLSCREEN ' + statLabel(target.stat)) : 'FULLSCREEN STATS';
    }
    return 'FULLSCREEN ' + String(target.view).toUpperCase();
  }

  function updateMetricSelection() {
    for (var i = 0; i < els.metricCards.length; i += 1) {
      var card = els.metricCards[i];
      var stat = card.getAttribute('data-stat');
      var base = 'metric metric-' + (stat === 'uptime' ? 'up' : stat);
      card.className = base + (stat === state.selectedStat ? ' selected' : '');
    }
  }

  function renderDisplayMode() {
    var cls = [];
    if (state.fullscreen) {
      cls.push('fullscreen');
      cls.push('fullscreen-' + state.tab);
      if (state.tab === 'stats') {
        if (state.fullStat) {
          cls.push('fullscreen-single');
          cls.push('fullscreen-stat-' + state.fullStat);
        } else {
          cls.push('fullscreen-all');
        }
      }
    }
    els.app.className = cls.join(' ');
    els.app.setAttribute('data-fullscreen', state.fullscreen ? 'true' : 'false');
    els.app.setAttribute('data-full-stat', state.fullStat || '');
    els.app.setAttribute('data-selected-stat', state.selectedStat || '');
    updateMetricSelection();
    syncSoftkeys();
  }

  function applyDisplayState(display, opts) {
    if (!display) { return false; }
    var options = opts || {};
    var target = { mode: display.mode, view: display.view, stat: display.stat || null };
    if (displayMatches(target)) { return false; }
    var wasFullscreen = state.fullscreen;
    if (target.mode === 'fullscreen') {
      if (target.view !== state.tab) {
        state.applyingDisplay = true;
        try {
          setActiveTab(target.view);
        } finally {
          state.applyingDisplay = false;
        }
      }
      if (!wasFullscreen) {
        blurActiveElement();
      }
      state.fullscreen = true;
      if (target.view === 'stats') {
        state.selectedStat = target.stat || null;
        state.fullStat = target.stat || null;
      } else {
        state.fullStat = null;
      }
    } else {
      state.fullscreen = false;
      state.fullStat = null;
    }
    renderDisplayMode();
    if (options.toast) {
      showToast(options.toast, false);
    }
    return true;
  }

  function cancelDisplayFetch() {
    state.displaySeq += 1;
    safeAbort(state.displayXhr);
    state.displayXhr = null;
    state.displayBusy = false;
  }

  function sendDisplayPost() {
    if (state.displayPostBusy) { return; }
    var next = state.displayPostNext;
    if (!next) { return; }
    state.displayPostNext = null;
    state.displayPostBusy = true;
    state.displayPostSeq += 1;
    var seq = state.displayPostSeq;
    state.displayPostXhr = request('POST', '/api/display', {
      mode: next.mode,
      view: next.view,
      stat: next.stat
    }, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.displayPostSeq) { return; }
      state.displayPostBusy = false;
      state.displayPostXhr = null;
      if (!err && data && data.display) {
        var served = normalizeDisplay(data.display);
        if (served) {
          state.displayRev = served.rev;
          if (!state.displayPostNext && !displayMatches(served)) {
            applyDisplayState(served, { toast: '' });
          }
        }
      }
      if (state.displayPostNext) {
        sendDisplayPost();
      }
    });
  }

  function pushDisplayState(payload) {
    state.displayPostNext = {
      mode: payload.mode,
      view: payload.view || null,
      stat: payload.stat || null
    };
    if (!state.displayPostBusy) {
      sendDisplayPost();
    }
  }

  function localApplyDisplay(target, toastMessage) {
    cancelDisplayFetch();
    applyDisplayState(target, { toast: toastMessage || '' });
    pushDisplayState(target);
  }

  function loadDisplayState(silent) {
    if (state.modalOpen || state.displayBusy || state.displayPostBusy) { return; }
    state.displayBusy = true;
    state.displaySeq += 1;
    var seq = state.displaySeq;
    state.displayXhr = request('GET', '/api/display', null, REQUEST_TIMEOUT_MS, function (err, status, data) {
      if (seq !== state.displaySeq) { return; }
      state.displayBusy = false;
      state.displayXhr = null;
      if (err || !data) { return; }
      var served = normalizeDisplay(data);
      if (!served) { return; }
      if (state.modalOpen || state.displayPostBusy) { return; }
      if (state.displayRev === served.rev && displayMatches(served)) { return; }
      var differs = !displayMatches(served);
      state.displayRev = served.rev;
      if (differs) {
        applyDisplayState(served, { toast: 'REMOTE: ' + displaySummary(served) });
      }
    });
  }

  function stopDisplayPolling() {
    if (state.displayTimer) {
      window.clearInterval(state.displayTimer);
      state.displayTimer = null;
    }
    cancelDisplayFetch();
    state.displayPostSeq += 1;
    safeAbort(state.displayPostXhr);
    state.displayPostXhr = null;
    state.displayPostBusy = false;
    state.displayPostNext = null;
  }

  function startDisplayPolling() {
    stopDisplayPolling();
    loadDisplayState(false);
    state.displayTimer = window.setInterval(function () {
      if (!state.modalOpen) { loadDisplayState(true); }
    }, DISPLAY_INTERVAL_MS);
  }

  function enterSingleStatFullscreen(stat) {
    if (!stat) { return; }
    state.selectedStat = stat;
    localApplyDisplay(
      { mode: 'fullscreen', view: 'stats', stat: stat },
      'FULLSCREEN ' + statLabel(stat) + ' - # EXIT'
    );
  }

  function exitFullscreenLocal() {
    if (!state.fullscreen) { return; }
    localApplyDisplay({ mode: 'normal', view: null, stat: null }, 'FULLSCREEN OFF');
  }

  function toggleFullscreenLocal() {
    if (state.modalOpen) { return; }
    if (state.fullscreen) {
      exitFullscreenLocal();
      return;
    }
    var stat = state.tab === 'stats' ? (state.selectedStat || null) : null;
    var target = { mode: 'fullscreen', view: state.tab, stat: stat };
    localApplyDisplay(target, displaySummary(target) + ' - # EXIT');
  }

  function selectStat(stat) {
    if (STATS_KEYS.indexOf(stat) === -1 || state.tab !== 'stats') { return; }
    if (state.selectedStat === stat) { return; }
    state.selectedStat = stat;
    if (state.fullscreen && state.tab === 'stats' && state.fullStat) {
      /* In single-stat fullscreen, cycling also updates the shared display state. */
      state.fullStat = stat;
      cancelDisplayFetch();
      renderDisplayMode();
      pushDisplayState({ mode: 'fullscreen', view: 'stats', stat: stat });
    } else {
      renderDisplayMode();
    }
  }

  function moveStatSelection(delta) {
    if (state.tab !== 'stats') { return; }
    var idx = state.selectedStat ? STATS_KEYS.indexOf(state.selectedStat) : -1;
    var next;
    if (idx === -1) {
      next = delta > 0 ? STATS_KEYS[0] : STATS_KEYS[STATS_KEYS.length - 1];
    } else {
      next = STATS_KEYS[(idx + delta + STATS_KEYS.length) % STATS_KEYS.length];
    }
    selectStat(next);
  }

  function onMetricClick(stat) {
    if (state.modalOpen || state.tab !== 'stats') { return; }
    if (state.fullscreen && state.fullStat) {
      exitFullscreenLocal();
      return;
    }
    if (state.selectedStat !== stat) {
      selectStat(stat);
      return;
    }
    enterSingleStatFullscreen(stat);
  }

  /* ---------- Tabs, softkeys and actions ---------- */

  function applyTabUi() {
    els.app.setAttribute('data-tab', state.tab);
    for (var i = 0; i < els.tabs.length; i += 1) {
      var tabEl = els.tabs[i];
      var on = tabEl.getAttribute('data-tab') === state.tab;
      tabEl.className = 'tab' + (on ? ' active' : '');
      tabEl.setAttribute('aria-selected', on ? 'true' : 'false');
    }
    for (var j = 0; j < els.views.length; j += 1) {
      var viewEl = els.views[j];
      var active = viewEl.getAttribute('data-view') === state.tab;
      viewEl.className = 'view' + (active ? ' active' : '');
      viewEl.setAttribute('aria-hidden', active ? 'false' : 'true');
    }
  }

  function reloadActiveTab() {
    if (state.tab === 'stats') {
      startStatsPolling();
    } else if (state.tab === 'todo') {
      renderTodos();
      startTodoPolling();
    } else if (state.tab === 'gif') {
      startGifPolling();
    }
    startDisplayPolling();
    syncSoftkeys();
  }

  function setActiveTab(tab) {
    if (state.modalOpen) { return; }
    if (TABS.indexOf(tab) === -1) { return; }
    if (document.activeElement && document.activeElement.blur) {
      try { document.activeElement.blur(); } catch (e) { /* ignore */ }
    }
    stopStatsPolling();
    stopGifPolling();
    stopTodoPolling();
    hideToast();
    state.tab = tab;
    storageSet(STORAGE_TAB, tab);
    applyTabUi();
    if (tab === 'stats') {
      startStatsPolling();
    } else if (tab === 'todo') {
      renderTodos();
      startTodoPolling();
    } else if (tab === 'gif') {
      startGifPolling();
    }
    if (state.fullscreen && !state.applyingDisplay) {
      if (tab !== 'stats') { state.fullStat = null; }
      cancelDisplayFetch();
      renderDisplayMode();
      pushDisplayState({
        mode: 'fullscreen',
        view: tab,
        stat: tab === 'stats' ? (state.fullStat || null) : null
      });
    } else {
      syncSoftkeys();
    }
  }

  function manualSync() {
    if (state.modalOpen) { return; }
    if (state.tab === 'stats') {
      loadStats(true);
    } else if (state.tab === 'todo') {
      loadTodos({ manual: true });
    } else if (state.tab === 'gif') {
      loadLatest(true, true);
    }
  }

  function handleCenter() {
    if (state.modalOpen) {
      submitUrlModal();
      return;
    }
    if (state.tab === 'stats') {
      if (state.selectedStat && !(state.fullscreen && state.fullStat === state.selectedStat)) {
        enterSingleStatFullscreen(state.selectedStat);
      } else {
        loadStats(true);
      }
      return;
    }
    if (state.tab === 'todo') {
      var active = document.activeElement;
      if (active === els.todoInput) {
        addTodo();
      } else if (isTodoRow(active)) {
        toggleTodo(active.getAttribute('data-id'));
      } else {
        els.todoInput.focus();
        syncSoftkeys();
      }
      return;
    }
    if (state.tab === 'gif') {
      if (document.activeElement === els.localBtn) {
        openLocalPicker();
      } else {
        loadLatest(true, true);
      }
    }
  }

  function syncSoftkeys() {
    var left = 'URL';
    var center = 'REFRESH';
    var right = 'SYNC';
    var rightDisabled = false;
    var active = document.activeElement;
    if (state.modalOpen) {
      left = 'CANCEL';
      center = 'SAVE';
      right = '';
      rightDisabled = true;
    } else if (state.tab === 'stats') {
      if (state.selectedStat && !(state.fullscreen && state.fullStat === state.selectedStat)) {
        center = 'OPEN';
      }
    } else if (state.tab === 'todo') {
      if (active === els.todoInput) {
        center = 'ADD';
      } else if (isTodoRow(active)) {
        center = 'TOGGLE';
      } else {
        center = 'ADD';
      }
    } else {
      center = (active === els.localBtn) ? 'PICK' : 'RELOAD';
    }
    els.keyLeft.textContent = left;
    els.keyLeft.disabled = false;
    els.keyCenter.textContent = center;
    els.keyCenter.disabled = false;
    els.keyRight.textContent = right;
    els.keyRight.disabled = rightDisabled;
  }

  /* ---------- Hardware keypad + desktop fallbacks ---------- */

  function isSoftLeftKey(evt) {
    return evt.key === 'SoftLeft' || evt.key === 'F1' || evt.code === 'F13';
  }

  function isSoftRightKey(evt) {
    return evt.key === 'SoftRight' || evt.key === 'F2' || evt.code === 'F15';
  }

  function handleKeyDown(evt) {
    if (evt.altKey || evt.ctrlKey || evt.metaKey) { return; }
    var key = evt.key || '';
    var active = document.activeElement;
    var editing = !!(active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA'));
    var fallbackSoftLeft = key === '[' && !editing;
    var fallbackSoftRight = key === ']' && !editing;
    var softLeft = isSoftLeftKey(evt) || fallbackSoftLeft;
    var softRight = isSoftRightKey(evt) || fallbackSoftRight;

    if (state.modalOpen) {
      if (key === 'Enter') {
        if (evt.isComposing) { return; }
        evt.preventDefault();
        submitUrlModal();
        return;
      }
      if (key === 'Escape' || key === 'Esc') {
        evt.preventDefault();
        closeUrlModal();
        return;
      }
      if (softLeft) {
        evt.preventDefault();
        closeUrlModal();
      }
      /* SoftRight and all text-editing keys keep native behavior here. */
      return;
    }

    if (softLeft) {
      evt.preventDefault();
      openUrlModal();
      return;
    }
    if (softRight) {
      evt.preventDefault();
      manualSync();
      return;
    }

    if ((key === '#' || evt.keyCode === 35 || key === 'f' || key === 'F') && !editing) {
      evt.preventDefault();
      toggleFullscreenLocal();
      return;
    }

    if (key === 'Enter') {
      if (evt.isComposing) { return; }
      evt.preventDefault();
      handleCenter();
      return;
    }

    if (key === 'Escape' || key === 'Esc') {
      if (editing) {
        evt.preventDefault();
        try { active.blur(); } catch (e) { /* ignore */ }
        if (state.tab === 'todo') {
          ensureTodoFocus(null);
        }
        syncSoftkeys();
      } else if (state.fullscreen) {
        evt.preventDefault();
        exitFullscreenLocal();
      } else if (state.tab === 'gif' && active === els.localBtn) {
        evt.preventDefault();
        setGifLocalFocus(false);
      }
      return;
    }

    if (key === 'ArrowLeft' || key === 'ArrowRight') {
      if (editing) { return; } /* keep caret movement inside inputs */
      evt.preventDefault();
      var dir = key === 'ArrowRight' ? 1 : -1;
      var idx = TABS.indexOf(state.tab);
      setActiveTab(TABS[(idx + dir + TABS.length) % TABS.length]);
      return;
    }

    if (key === 'ArrowUp' || key === 'ArrowDown') {
      var delta = key === 'ArrowDown' ? 1 : -1;
      if (state.tab === 'stats') {
        evt.preventDefault();
        moveStatSelection(delta);
      } else if (state.tab === 'todo') {
        evt.preventDefault();
        moveTodoFocus(delta);
      } else if (state.tab === 'gif') {
        evt.preventDefault();
        if (delta > 0) {
          if (active !== els.localBtn) { setGifLocalFocus(true); }
        } else if (active === els.localBtn) {
          setGifLocalFocus(false);
        }
      }
    }
  }

  /* ---------- Wiring ---------- */

  function preventMouseFocus(el) {
    if (!el) { return; }
    el.addEventListener('mousedown', function (evt) { evt.preventDefault(); });
  }

  function cacheElements() {
    function id(x) { return document.getElementById(x); }
    els.app = id('app');
    els.serverRow = id('server-row');
    els.serverUrl = id('server-url');
    els.conn = id('conn');
    els.connText = id('conn-text');
    els.tabs = document.querySelectorAll('#tabs .tab');
    els.views = document.querySelectorAll('#stage .view');
    els.metricCards = document.querySelectorAll('#view-stats .metric');
    els.keyLeft = id('key-left');
    els.keyCenter = id('key-center');
    els.keyRight = id('key-right');
    els.modal = id('url-modal');
    els.urlInput = id('url-input');
    els.urlError = id('url-error');
    els.toast = id('toast');

    els.statsState = id('stats-state');
    els.statsStateText = els.statsState.getElementsByTagName('span')[0];
    els.statsHost = id('stats-host');
    els.statsFoot = id('stats-foot');
    els.statCpu = id('stat-cpu');
    els.statRam = id('stat-ram');
    els.statDisk = id('stat-disk');
    els.statUptime = id('stat-uptime');
    els.statUptimeSub = id('stat-uptime-sub');
    els.barCpu = id('bar-cpu');
    els.barRam = id('bar-ram');
    els.barDisk = id('bar-disk');
    els.subCpu = id('sub-cpu');
    els.subRam = id('sub-ram');
    els.subDisk = id('sub-disk');

    els.todoInput = id('todo-input');
    els.todoAddBtn = id('todo-add-btn');
    els.todoCount = id('todo-count');
    els.todoState = id('todo-state');
    els.todoList = id('todo-list');

    els.gifStatus = id('gif-status');
    els.dropLink = id('drop-link');
    els.gifEmpty = id('gif-empty');
    els.gifEmptyTitle = els.gifEmpty.querySelector('.gif-empty-title');
    els.gifEmptySub = els.gifEmpty.querySelector('.gif-empty-sub');
    els.gifImg = id('gif-view');
    els.gifName = id('gif-name');
    els.localBtn = id('local-pick-btn');
    els.localInput = id('local-gif');
  }

  function bindEvents() {
    var i;
    for (i = 0; i < els.tabs.length; i += 1) {
      (function (tabEl) {
        preventMouseFocus(tabEl);
        tabEl.addEventListener('click', function () {
          setActiveTab(tabEl.getAttribute('data-tab'));
        });
      })(els.tabs[i]);
    }

    for (i = 0; i < els.metricCards.length; i += 1) {
      (function (card) {
        var stat = card.getAttribute('data-stat');
        card.addEventListener('click', function () {
          onMetricClick(stat);
        });
      })(els.metricCards[i]);
    }

    preventMouseFocus(els.keyLeft);
    preventMouseFocus(els.keyCenter);
    preventMouseFocus(els.keyRight);
    preventMouseFocus(els.todoAddBtn);

    els.keyLeft.addEventListener('click', function () {
      if (state.modalOpen) { closeUrlModal(); } else { openUrlModal(); }
    });
    els.keyCenter.addEventListener('click', function () {
      handleCenter();
    });
    els.keyRight.addEventListener('click', function () {
      if (!els.keyRight.disabled) { manualSync(); }
    });
    els.serverRow.addEventListener('click', function () {
      if (!state.modalOpen) { openUrlModal(); }
    });
    els.modal.addEventListener('click', function (evt) {
      if (evt.target === els.modal) { closeUrlModal(); }
    });

    els.todoInput.addEventListener('focus', function () { syncSoftkeys(); });
    els.todoInput.addEventListener('blur', function () { syncSoftkeys(); });
    els.todoAddBtn.addEventListener('click', function () { addTodo(); });

    els.localBtn.addEventListener('click', function () { openLocalPicker(); });
    els.localInput.addEventListener('change', onLocalFileChange);
    els.localBtn.addEventListener('focus', function () {
      if (state.tab === 'gif' && !state.modalOpen) {
        els.localBtn.className = 'local-btn focused';
        syncSoftkeys();
      }
    });
    els.localBtn.addEventListener('blur', function () {
      if (state.tab === 'gif' && !state.modalOpen) {
        els.localBtn.className = 'local-btn';
        syncSoftkeys();
      }
    });

    document.addEventListener('keydown', handleKeyDown, true);
  }

  function init() {
    cacheElements();
    state.serverUrl = loadInitialServer();
    var savedTab = storageGet(STORAGE_TAB);
    state.tab = TABS.indexOf(savedTab) !== -1 ? savedTab : 'gif';
    updateServerUi();
    resetStatsView();
    setTodoState('READY', '');
    setGifStatus('IDLE', '');
    setGifName('NO GIF YET');
    setConnection('idle', 'LAN');
    bindEvents();
    applyTabUi();
    renderTodos();
    renderDisplayMode();

    if (state.tab === 'stats') {
      startStatsPolling();
    } else if (state.tab === 'todo') {
      startTodoPolling();
    } else {
      startGifPolling();
    }
    startDisplayPolling();
    syncSoftkeys();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
