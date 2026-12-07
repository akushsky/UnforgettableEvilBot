const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM, VirtualConsole } = require('jsdom');

const WEB_DIR = path.join(__dirname, '..');
const TEMPLATES_DIR = path.join(WEB_DIR, 'templates');
const SESSION_GUARD_JS = path.join(WEB_DIR, 'static', 'js', 'session-guard.js');

const USERS_DOM = `
  <div id="qrModal"></div>
  <div id="createUserModal"></div>
  <div id="qr-container"></div>
  <div id="qr-progress"><div class="progress-bar"></div></div>
  <div id="pair-code-result"></div>
  <input id="pair-phone-input">
  <div id="toast-container"></div>
`;

const USER_DETAIL_DOM = `
  <div class="container-fluid">
    <div id="qr-container"></div>
    <div id="qr-progress"><div class="progress-bar"></div></div>
    <button id="generate-qr-btn"></button>
    <button id="generate-digest-btn"></button>
    <div id="settingsModal"></div>
    <div id="cleanupSettingsModal"><form id="cleanupSettingsForm"></form></div>
    <div id="whatsapp-phones-list"></div>
    <div id="available-chats-container"></div>
    <div id="digestsHistoryContent"></div>
    <div id="digestContentModal">
      <div id="digestContentTitle"></div>
      <div id="digestContentBody"></div>
    </div>
    <div id="editChatNameModal">
      <form id="editChatNameForm"><input id="custom_chat_name" name="custom_name"></form>
    </div>
    <select id="digest_preference_id"><option>Telegram</option></select>
    <div id="telegram-settings"></div>
    <div id="whatsapp-settings"></div>
    <div id="toast-container"></div>
  </div>
`;

const DASHBOARD_DOM = `
  <div id="cleanupModal"></div>
  <div id="systemStatusModal"></div>
  <div id="cleanupContent"></div>
  <button type="button" class="btn btn-warning run-cleanup-btn" id="cleanup-btn">
    <i class="fas fa-broom me-2"></i>Выполнить очистку
  </button>
`;

function extractInlineScript(
  templateName,
  { monitoredChatNames = {}, username = 'testuser' } = {}
) {
  const html = fs.readFileSync(path.join(TEMPLATES_DIR, templateName), 'utf8');
  const blockStart = html.indexOf('{% block scripts %}');
  const start = html.indexOf('<script>', blockStart);
  const end = html.indexOf('</script>', start);
  assert.ok(start !== -1 && end !== -1, `${templateName}: inline script not found`);
  let code = html.slice(start + '<script>'.length, end);
  code = code
    .replace(
      /\{\{\s*monitored_chat_names\s*\|\s*tojson\s*\}\}/g,
      JSON.stringify(monitoredChatNames)
    )
    .replace(
      /\{\{\s*user\.username\s*\|\s*tojson\s*\}\}/g,
      JSON.stringify(username)
    )
    .replace(/\{\{\s*user\.id\s*\}\}/g, '7')
    .replace(/\{\{\s*user\.username\s*\}\}/g, username);
  assert.ok(!/\{\{/.test(code), `${templateName}: unsubstituted {{ }} left in script`);
  return code;
}

// dashboard.html does not use {% block scripts %}; its inline code lives in the
// last <script> tag without a src attribute.
function extractDashboardScript() {
  const html = fs.readFileSync(path.join(TEMPLATES_DIR, 'dashboard.html'), 'utf8');
  const marker = '<script>';
  const start = html.lastIndexOf(marker);
  const end = html.indexOf('</script>', start);
  assert.ok(start !== -1 && end !== -1, 'dashboard.html: inline script not found');
  const code = html.slice(start + marker.length, end);
  assert.ok(!/\{\{/.test(code), 'dashboard.html: unsubstituted {{ }} left in script');
  return code;
}

function makeBootstrapStub() {
  const modals = [];
  return {
    modals,
    Modal: class {
      constructor(el) {
        this.el = el;
        modals.push({ el, shown: false });
      }
      show() {
        this.el.__shown = (this.el.__shown || 0) + 1;
      }
      hide() {}
      static getInstance() {
        return { hide() {} };
      }
    },
    Toast: class {
      constructor(el) {
        this.el = el;
      }
      show() {}
    },
  };
}

function makeDom(bodyHtml, { url = 'https://admin.test/', timers = 'manual' } = {}) {
  const dom = new JSDOM(
    `<!DOCTYPE html><html><body>${bodyHtml}</body></html>`,
    { url, runScripts: 'outside-only' }
  );
  const { window } = dom;
  const fetchCalls = [];
  const intervals = [];
  window.fetch = async (fetchUrl, options = {}) => {
    fetchCalls.push({ url: fetchUrl, options });
    return { ok: true, status: 200, json: async () => ({ status: 'success' }) };
  };
  window.bootstrap = makeBootstrapStub();
  window.alert = () => {};
  window.confirm = () => true;
  window.IntersectionObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  if (timers === 'manual') {
    window.setInterval = (fn, ms) => {
      intervals.push({ fn, ms });
      return intervals.length;
    };
    window.clearInterval = () => {};
    window.setTimeout = (fn) => {
      return 0;
    };
    window.clearTimeout = () => {};
  }
  window.HTMLFormElement.prototype.submit = function submit() {};
  return { dom, window, fetchCalls, intervals };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));
const flushAll = async (n = 10) => {
  for (let i = 0; i < n; i++) await flush();
};

test('user_detail: phone inputs use backend field names and submit both values', () => {
  const html = fs.readFileSync(
    path.join(TEMPLATES_DIR, 'user_detail.html'),
    'utf8'
  );
  assert.ok(!html.includes('phone_numbers[]'), 'bracketed phone_numbers[] still used');
  assert.ok(!html.includes('phone_display_names[]'), 'bracketed phone_display_names[] still used');

  const dom = new JSDOM(`<!DOCTYPE html><html><body>${html}</body></html>`);
  const { document } = dom.window;
  const form = document.querySelector('form[action*="/settings"]');
  assert.ok(form, 'settings form found in template');
  assert.ok(
    form.querySelector('input[name="phone_numbers"]'),
    'phone_numbers input missing'
  );
  assert.ok(
    form.querySelector('input[name="phone_display_names"]'),
    'phone_display_names input missing'
  );

  const formData = new dom.window.FormData(form);
  assert.deepEqual(formData.getAll('phone_numbers'), ['{{ phone.phone_number }}']);
  assert.equal(formData.getAll('phone_display_names').length, 1);
});

test('user_detail: addPhone appends inputs with backend field names', () => {
  const { window } = makeDom(USER_DETAIL_DOM);
  window.eval(extractInlineScript('user_detail.html'));
  window.addPhone();
  const list = window.document.getElementById('whatsapp-phones-list');
  assert.equal(list.querySelectorAll('input[name="phone_numbers"]').length, 1);
  assert.equal(list.querySelectorAll('input[name="phone_display_names"]').length, 1);
  assert.equal(list.querySelectorAll('input[name="phone_numbers[]"]').length, 0);
});

test('users: waiting for QR polls /qr/check, /qr is called exactly once', async () => {
  const { window, fetchCalls, intervals } = makeDom(USERS_DOM);
  window.fetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    const body = url.endsWith('/qr')
      ? { status: 'pending' }
      : { status: 'not_ready' };
    return { ok: true, status: 200, json: async () => body };
  };
  window.eval(extractInlineScript('users.html'));

  const btn = window.document.createElement('button');
  await window.connectWhatsApp(7, btn);

  assert.deepEqual(
    fetchCalls.map((c) => c.url),
    ['/admin/users/7/qr'],
    'connect must issue exactly one /qr request'
  );

  // Fire every captured interval callback several times.
  for (let round = 0; round < 3; round++) {
    for (const iv of intervals) {
      await iv.fn();
    }
    await flushAll();
  }

  const qrInitCalls = fetchCalls.filter((c) => c.url.endsWith('/qr'));
  const qrCheckCalls = fetchCalls.filter((c) => c.url.endsWith('/qr/check'));
  assert.equal(qrInitCalls.length, 1, '/qr must not be polled while waiting');
  assert.ok(qrCheckCalls.length >= 3, '/qr/check must be polled instead');
});

test('users: pairing_blocked shows reset button which cleans up and restarts pairing', async () => {
  const { window, fetchCalls, intervals } = makeDom(USERS_DOM);
  let checkResult = { status: 'not_ready' };
  window.fetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    let body;
    if (url.endsWith('/whatsapp/cleanup')) {
      body = { status: 'success' };
    } else if (url.endsWith('/qr/check')) {
      body = checkResult;
    } else if (url.endsWith('/qr')) {
      body = { status: 'pending' };
    } else {
      body = { status: 'success' };
    }
    return { ok: true, status: 200, json: async () => body };
  };
  let confirmMessage = null;
  window.confirm = (msg) => {
    confirmMessage = msg;
    return true;
  };
  window.eval(extractInlineScript('users.html'));

  await window.connectWhatsApp(7, window.document.createElement('button'));
  checkResult = { status: 'not_ready', pairing_blocked: true, pairing_block_reason: 'blocked' };
  for (const iv of intervals) {
    await iv.fn();
  }
  await flushAll();

  const resetBtn = window.document.querySelector('.reset-pairing-btn');
  assert.ok(resetBtn, 'reset-pairing button must be rendered on pairing_blocked');
  assert.ok(resetBtn.textContent.includes('Сбросить состояние привязки'));

  resetBtn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await flushAll();

  assert.ok(confirmMessage, 'reset must ask for confirmation');
  assert.ok(confirmMessage.includes('QR'), 'confirmation must mention a new QR is required');
  const urls = fetchCalls.map((c) => c.url);
  const cleanupIdx = urls.indexOf('/admin/users/7/whatsapp/cleanup');
  assert.ok(cleanupIdx !== -1, 'cleanup endpoint was not called');
  assert.equal(
    fetchCalls[cleanupIdx].options.method,
    'POST',
    'cleanup must be a POST'
  );
  assert.equal(urls[urls.length - 1], '/admin/users/7/qr', 'pairing flow must restart after cleanup');
});

test('dashboard: runCleanup disables the real button and confirms with preview numbers', async () => {
  const { window, fetchCalls } = makeDom(DASHBOARD_DOM);
  let disabledDuringCleanup = null;
  window.fetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    if (url === '/admin/storage/cleanup') {
      const btn = window.document.getElementById('cleanup-btn');
      disabledDuringCleanup = btn.disabled;
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          cleanup_results: {
            messages: { messages_deleted: 5 },
            digests: { digests_deleted: 2 },
            system_logs: { logs_deleted: 9 },
          },
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        storage_stats: { total_messages: 100 },
        preview: {
          messages_to_delete: 5,
          digests_to_delete: 2,
          system_logs_to_delete: 9,
          retention_hours: 24,
        },
      }),
    };
  };
  let confirmMessage = null;
  window.confirm = (msg) => {
    confirmMessage = msg;
    return true;
  };
  window.eval(extractDashboardScript());

  const btn = window.document.getElementById('cleanup-btn');
  // Click the <i> icon inside the button: event.target is the icon, the
  // delegated handler must still disable the real button.
  btn.querySelector('i').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await flushAll();

  assert.equal(disabledDuringCleanup, true, 'real button was not disabled for the request');
  assert.equal(btn.disabled, false, 'button must be re-enabled afterwards');
  assert.ok(confirmMessage, 'confirmation was not requested');
  assert.ok(confirmMessage.includes('Будет удалено'), 'confirm must state what will be deleted');
  for (const needle of ['5 сообщений', '24', '2 дайджестов', '9 записей логов', 'Отменить нельзя']) {
    assert.ok(confirmMessage.includes(needle), `confirm text missing "${needle}": ${confirmMessage}`);
  }
  const cleanupCall = fetchCalls.find((c) => c.url === '/admin/storage/cleanup');
  assert.equal(cleanupCall.options.method, 'POST');
});

test('user_detail: runManualCleanup disables the real button and confirms with preview numbers', async () => {
  const { window, fetchCalls } = makeDom(USER_DETAIL_DOM);
  const btn = window.document.createElement('button');
  btn.className = 'manual-cleanup-btn';
  btn.innerHTML = '<i class="fas fa-broom"></i>';
  window.document.body.appendChild(btn);

  let disabledDuringCleanup = null;
  window.fetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    if (url === '/admin/storage/cleanup') {
      disabledDuringCleanup = btn.disabled;
      return {
        ok: true,
        status: 200,
        json: async () => ({
          status: 'success',
          cleanup_results: {
            messages: { messages_deleted: 1 },
            digests: { digests_deleted: 1 },
            system_logs: { logs_deleted: 1 },
          },
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        status: 'success',
        preview: {
          messages_to_delete: 3,
          digests_to_delete: 1,
          system_logs_to_delete: 7,
          retention_hours: 48,
        },
      }),
    };
  };
  let confirmMessage = null;
  window.confirm = (msg) => {
    confirmMessage = msg;
    return true;
  };
  window.eval(extractInlineScript('user_detail.html'));

  btn.querySelector('i').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await flushAll();

  assert.equal(disabledDuringCleanup, true, 'real button was not disabled for the request');
  assert.equal(btn.disabled, false, 'button must be re-enabled afterwards');
  assert.ok(confirmMessage.includes('Будет удалено'), `unexpected confirm: ${confirmMessage}`);
  for (const needle of ['3 сообщений', '48', '1 дайджестов', '7 записей логов', 'Отменить нельзя']) {
    assert.ok(confirmMessage.includes(needle), `confirm text missing "${needle}": ${confirmMessage}`);
  }
  const cleanupCall = fetchCalls.find((c) => c.url === '/admin/storage/cleanup');
  assert.equal(cleanupCall.options.method, 'POST');
});

function makeGuardWindow() {
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', (e) => errors.push(e));
  const dom = new JSDOM('<!DOCTYPE html><html><body></body></html>', {
    url: 'https://admin.test/admin/users',
    runScripts: 'outside-only',
    virtualConsole,
  });
  const { window } = dom;
  let impl = async () => ({ status: 200, redirected: false, url: 'https://admin.test/health' });
  window.fetch = (...args) => impl(...args);
  window.eval(fs.readFileSync(SESSION_GUARD_JS, 'utf8'));
  return {
    window,
    errors,
    setImpl: (fn) => {
      impl = fn;
    },
  };
}

test('session-guard: redirects to login on 401', async () => {
  const { window, errors, setImpl } = makeGuardWindow();
  setImpl(async () => ({ status: 401, redirected: false, url: 'https://admin.test/admin/system/status' }));
  await window.fetch('/admin/system/status');
  await flushAll();
  assert.ok(
    errors.some((e) => /navigation/i.test(String(e && e.message))),
    'expected a navigation attempt to /admin/login'
  );
});

test('session-guard: redirects when response was redirected to /admin/login', async () => {
  const { window, errors, setImpl } = makeGuardWindow();
  setImpl(async () => ({ status: 200, redirected: true, url: 'https://admin.test/admin/login?next=/admin/users' }));
  await window.fetch('/admin/users');
  await flushAll();
  assert.ok(
    errors.some((e) => /navigation/i.test(String(e && e.message))),
    'expected a navigation attempt to /admin/login'
  );
});

test('session-guard: passes other responses through untouched', async () => {
  const { window, errors, setImpl } = makeGuardWindow();
  const okResponse = { status: 200, redirected: false, url: 'https://admin.test/health' };
  setImpl(async () => okResponse);
  const result = await window.fetch('/health');
  assert.equal(result, okResponse, 'guard must return the original response');
  await flushAll();
  assert.equal(errors.length, 0, 'no navigation expected');

  const notFound = { status: 404, redirected: false, url: 'https://admin.test/nope' };
  setImpl(async () => notFound);
  assert.equal(await window.fetch('/nope'), notFound);
  const otherRedirect = { status: 200, redirected: true, url: 'https://admin.test/admin/users' };
  setImpl(async () => otherRedirect);
  assert.equal(await window.fetch('/admin/users'), otherRedirect);
  await flushAll();
  assert.equal(errors.length, 0, 'non-login redirects must pass through');
});

test('users: each ?error= code shows its message and reopens the create modal', async (t) => {
  const cases = {
    invalid_username: 'имя пользователя',
    invalid_email: 'email',
    weak_password: 'парол',
    exists: 'уже существует',
  };
  for (const [code, needle] of Object.entries(cases)) {
    await t.test(`error=${code}`, async () => {
      const { window } = makeDom(USERS_DOM, {
        url: `https://admin.test/admin/users?error=${code}`,
      });
      window.eval(extractInlineScript('users.html'));
      await flushAll();
      const alert = window.document.querySelector('.alert');
      assert.ok(alert, 'error alert was not rendered');
      assert.ok(alert.textContent.toLowerCase().includes(needle),
        `alert must mention "${needle}": ${alert.textContent}`);
      assert.ok(
        alert.classList.contains('alert-dismissible'),
        'alert must be dismissible'
      );
      const modal = window.document.getElementById('createUserModal');
      assert.ok(modal.__shown >= 1, 'create modal was not reopened');
    });
  }
});

test('user_detail: each ?error= code shows its message and reopens the settings modal', async (t) => {
  const cases = {
    invalid_interval: 'интервал',
    invalid_phone: 'телефон',
    invalid_preference: 'доставк',
  };
  for (const [code, needle] of Object.entries(cases)) {
    await t.test(`error=${code}`, async () => {
      const { window } = makeDom(USER_DETAIL_DOM, {
        url: `https://admin.test/admin/users/7?error=${code}`,
      });
      window.eval(extractInlineScript('user_detail.html'));
      await flushAll();
      const alert = window.document.querySelector('.alert');
      assert.ok(alert, 'error alert was not rendered');
      assert.ok(alert.textContent.toLowerCase().includes(needle),
        `alert must mention "${needle}": ${alert.textContent}`);
      assert.ok(
        alert.classList.contains('alert-dismissible'),
        'alert must be dismissible'
      );
      const modal = window.document.getElementById('settingsModal');
      assert.ok(modal.__shown >= 1, 'settings modal was not reopened');
    });
  }
});
