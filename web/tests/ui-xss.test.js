const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const WEB_DIR = path.join(__dirname, '..');
const TEMPLATES_DIR = path.join(WEB_DIR, 'templates');
const ADMIN_JS = path.join(WEB_DIR, 'static', 'js', 'admin.js');

const HOSTILE = '"><img src=x onerror="window.__xss=1">';
// Double quote breaks the attribute, ${...} would evaluate inside a template
// literal, and the trailing backtick used to break the naive escaping.
const HOSTILE_DIGEST =
  '"><img src=x onerror="window.__xss=1">${window.__xss=2}` tail';

const USER_DETAIL_DOM = `
  <div id="qr-container"></div>
  <div id="available-chats-container"></div>
  <div id="digestsHistoryContent"></div>
  <div id="digestContentModal">
    <div id="digestContentTitle"></div>
    <div id="digestContentBody"></div>
  </div>
  <div id="editChatNameModal">
    <form id="editChatNameForm"><input id="custom_chat_name" name="custom_name"></form>
  </div>
  <div id="cleanupSettingsModal"><form id="cleanupSettingsForm"></form></div>
  <select id="digest_preference_id"><option>Telegram</option></select>
  <div id="telegram-settings"></div>
  <div id="whatsapp-settings"></div>
`;

const USERS_DOM = `
  <div id="qrModal"></div>
  <div id="qr-container"></div>
  <div id="qr-progress"><div class="progress-bar"></div></div>
  <div id="pair-code-result"></div>
  <input id="pair-phone-input">
  <div id="toast-container"></div>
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

function makeDom(bodyHtml) {
  const dom = new JSDOM(
    `<!DOCTYPE html><html><body>${bodyHtml}</body></html>`,
    { url: 'https://admin.test/', runScripts: 'outside-only' }
  );
  const { window } = dom;
  const fetchCalls = [];
  window.fetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    return { ok: true, status: 200, json: async () => ({ status: 'success' }) };
  };
  window.bootstrap = {
    Modal: class {
      constructor(el) {
        this.el = el;
      }
      show() {}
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
  window.alert = () => {};
  window.confirm = () => true;
  window.setInterval = () => 0;
  window.setTimeout = () => 0;
  window.HTMLFormElement.prototype.submit = function submit() {};
  return { dom, window, fetchCalls };
}

function assertNoDangerousMarkup(container, label, { allowStaticHandlers = false } = {}) {
  for (const tag of ['img', 'script', 'svg', 'iframe', 'object', 'embed']) {
    assert.equal(
      container.querySelector(tag),
      null,
      `${label}: <${tag}> element was injected`
    );
  }
  container.querySelectorAll('*').forEach((el) => {
    for (const attr of el.attributes) {
      const name = attr.name.toLowerCase();
      const value = attr.value.toLowerCase();
      if (name.startsWith('on')) {
        if (allowStaticHandlers) {
          // Static handlers like onclick="generateQRCode()" are allowed, but
          // they must never carry untrusted data or markup.
          for (const needle of [HOSTILE.toLowerCase(), '__xss', '<img', '<script', 'javascript:', 'onerror']) {
            assert.ok(
              !value.includes(needle),
              `${label}: handler attribute ${attr.name} on <${el.tagName.toLowerCase()}> carries payload`
            );
          }
        } else {
          assert.fail(
            `${label}: event-handler attribute ${attr.name} on <${el.tagName.toLowerCase()}>`
          );
        }
      }
      assert.ok(
        !attr.value.trim().toLowerCase().startsWith('javascript:'),
        `${label}: javascript: URL in ${attr.name} of <${el.tagName.toLowerCase()}>`
      );
    }
  });
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

test('user_detail: loadDigestsHistory keeps digest content out of markup', async () => {
  const { window } = makeDom(USER_DETAIL_DOM);
  window.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      status: 'success',
      total: 1,
      digests: [
        {
          id: 42,
          created_at: '2026-12-01T10:00:00Z',
          message_count: 3,
          telegram_sent: true,
          whatsapp_sent: false,
          digest_content: HOSTILE_DIGEST,
        },
      ],
    }),
  });
  // A username containing a template-literal interpolation must stay inert.
  window.eval(
    extractInlineScript('user_detail.html', { username: '${window.__xss=9}' })
  );
  await window.loadDigestsHistory();

  const container = window.document.getElementById('digestsHistoryContent');
  assert.equal(window.__xss, undefined, 'payload executed');
  assertNoDangerousMarkup(container, 'digests history');
  assert.ok(
    container.textContent.includes('${window.__xss=9}'),
    'hostile username must be visible as text'
  );

  const viewBtn = container.querySelector('.view-digest-btn');
  assert.ok(viewBtn, 'view-digest button was rendered');
  assert.equal(viewBtn.getAttribute('data-digest-id'), '42');
  viewBtn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));

  const body = window.document.getElementById('digestContentBody');
  assert.equal(body.textContent, HOSTILE_DIGEST);
  assert.equal(body.children.length, 0, 'digest content created elements');
  assert.equal(window.__xss, undefined);
});

test('user_detail: loadAvailableChats escapes chat name and monitored name', async () => {
  const monitoredChatId = '120363@g.us';
  const monitoredChatNames = { [monitoredChatId]: `${HOSTILE} nickname` };
  const { window } = makeDom(USER_DETAIL_DOM);
  window.fetch = async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      status: 'success',
      chats: [
        { id: monitoredChatId, name: HOSTILE, isGroup: true },
        { id: '222@c.us', name: HOSTILE, isGroup: false },
      ],
    }),
  });
  window.eval(extractInlineScript('user_detail.html', { monitoredChatNames }));
  await window.loadAvailableChats();

  const container = window.document.getElementById('available-chats-container');
  assert.equal(window.__xss, undefined, 'payload executed');
  assertNoDangerousMarkup(container, 'available chats');
  assert.ok(
    container.textContent.includes(HOSTILE),
    'hostile chat name must be visible as text'
  );
  assert.ok(
    container.textContent.includes(`${HOSTILE} nickname`),
    'hostile monitored name must be visible as text'
  );

  const addBtn = container.querySelector('.add-chat-btn');
  assert.ok(addBtn, 'add-chat button rendered for unmonitored chat');
  assert.equal(
    addBtn.getAttribute('data-chat-name'),
    encodeURIComponent(HOSTILE)
  );
});

test('user_detail: showError renders the message as text', () => {
  const { window } = makeDom(USER_DETAIL_DOM);
  window.eval(extractInlineScript('user_detail.html'));
  window.showError(HOSTILE);
  const container = window.document.getElementById('qr-container');
  assert.equal(window.__xss, undefined);
  assertNoDangerousMarkup(container, 'showError', { allowStaticHandlers: true });
  assert.ok(container.textContent.includes(HOSTILE));
});

test('user_detail: showToast renders the message as text', () => {
  const { window } = makeDom(USER_DETAIL_DOM);
  window.eval(fs.readFileSync(ADMIN_JS, 'utf8'));
  window.eval(extractInlineScript('user_detail.html'));
  window.showToast(HOSTILE, 'danger');
  const toast = window.document.querySelector('#toast-container .toast');
  assert.ok(toast, 'toast was rendered');
  assert.equal(window.__xss, undefined);
  assertNoDangerousMarkup(toast, 'showToast');
  assert.equal(toast.querySelector('.toast-body').textContent, HOSTILE);
});

test('users: showError renders the message as text', () => {
  const { window } = makeDom(USERS_DOM);
  window.eval(extractInlineScript('users.html'));
  window.showError(HOSTILE);
  const container = window.document.getElementById('qr-container');
  assert.equal(window.__xss, undefined);
  assertNoDangerousMarkup(container, 'showError', { allowStaticHandlers: true });
  assert.ok(container.textContent.includes(HOSTILE));
});

test('users: showToast renders the message as text', () => {
  const { window } = makeDom(USERS_DOM);
  window.eval(fs.readFileSync(ADMIN_JS, 'utf8'));
  window.eval(extractInlineScript('users.html'));
  window.showToast(HOSTILE, 'danger');
  const toast = window.document.querySelector('#toast-container .toast');
  assert.ok(toast, 'toast was rendered');
  assert.equal(window.__xss, undefined);
  assertNoDangerousMarkup(toast, 'showToast');
  assert.equal(toast.querySelector('.toast-body').textContent, HOSTILE);
});

test('users: suspend button uses data attributes and calls the endpoint', async () => {
  const { window, fetchCalls } = makeDom(USERS_DOM);
  window.eval(fs.readFileSync(ADMIN_JS, 'utf8'));
  window.eval(extractInlineScript('users.html'));
  const btn = window.document.createElement('button');
  btn.className = 'suspend-user-btn';
  btn.dataset.userId = '7';
  btn.dataset.username = HOSTILE;
  window.document.body.appendChild(btn);

  btn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await flush();

  assert.equal(window.__xss, undefined);
  const suspendCalls = fetchCalls.filter(
    (c) => c.url === '/admin/users/7/suspend'
  );
  assert.equal(suspendCalls.length, 1, 'suspend endpoint was not called');
  assert.equal(suspendCalls[0].options.method, 'POST');

  const toast = window.document.querySelector('#toast-container .toast');
  assert.ok(toast, 'result toast was rendered');
  assert.ok(toast.textContent.includes(HOSTILE));
  assertNoDangerousMarkup(toast, 'suspend result toast');
});

test('admin.js: showToast renders the message as text', () => {
  const { window } = makeDom('<div id="toast-container"></div>');
  window.eval(fs.readFileSync(ADMIN_JS, 'utf8'));
  assert.equal(typeof window.showToast, 'function', 'global showToast exists');
  window.showToast(HOSTILE, 'danger');
  const toast = window.document.querySelector('#toast-container .toast');
  assert.ok(toast, 'toast was rendered');
  assert.equal(window.__xss, undefined);
  assertNoDangerousMarkup(toast, 'admin.js showToast');
  assert.equal(toast.querySelector('.toast-body').textContent, HOSTILE);
});
