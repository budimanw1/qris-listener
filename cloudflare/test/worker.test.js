import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { createHmac } from 'node:crypto';
import worker, { buildStaticSample, extractAmount, handleRequest, makeDynamicQris, runScheduled, verifyQrisCrc } from '../src/index.js';

function makeEnv() {
  const db = new DatabaseSync(':memory:');
  const DB = {
    prepare(sql) {
      return {
        _binds: [],
        bind(...args) { this._binds = args; return this; },
        async run() {
          const info = db.prepare(sql).run(...this._binds.map((v) => v ?? null));
          return { success: true, meta: { changes: Number(info.changes) } };
        },
        async first() { return db.prepare(sql).get(...this._binds.map((v) => v ?? null)) ?? null; },
        async all() { return { results: db.prepare(sql).all(...this._binds.map((v) => v ?? null)) }; },
      };
    },
    async batch(statements) {
      const out = [];
      for (const stmt of statements) out.push(await stmt.run());
      return out;
    },
  };
  return {
    DB, _db: db,
    QRIS_SECRET_ENCRYPTION_KEY: Buffer.alloc(32, 7).toString('base64'),
  };
}
const req = (path, { method = 'GET', body, headers = {} } = {}) => new Request(`https://qris.example.test${path}`, {
  method,
  headers: { 'content-type': 'application/json', ...headers },
  body: body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body)),
});
async function body(res) { return res.json(); }

test('QRIS dinamis dan parser nominal kompatibel', () => {
  const payload = buildStaticSample();
  assert.equal(verifyQrisCrc(payload), true);
  const dynamic = makeDynamicQris(payload, 10023);
  assert.equal(verifyQrisCrc(dynamic), true);
  assert.match(dynamic, /010212/);
  assert.match(dynamic, /540510023/);
  assert.equal(extractAmount('Pembayaran diterima Rp10.023,00', 'com.gojek.gopaymerchant'), 10023);
  assert.equal(extractAmount('Saldo Rp999.999 pembayaran masuk Rp12.345', 'id.dana'), 12345);
});

test('merchant, pairing HP, invoice unik, event, webhook Standard Webhooks', async () => {
  const env = makeEnv();
  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(register.status, 201);
  const registered = await body(register);
  assert.match(registered.api_key, /^qris_/);
  const cookie = register.headers.get('set-cookie').split(';')[0];
  const sessionHeaders = { cookie, 'x-csrf-token': registered.csrf_token };

  const storedMerchant = env._db.prepare('SELECT * FROM merchants').get();
  assert.equal(storedMerchant.api_key_hash.length, 64);
  assert.equal(JSON.stringify(storedMerchant).includes(registered.api_key), false);
  assert.match(storedMerchant.password_hash, /^pbkdf2_sha256\$/);

  const second = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'Lain', email: 'lain@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(second.status, 403);

  const addQris = await handleRequest(req('/api/merchant/qris', {
    method: 'POST', headers: sessionHeaders,
    body: { label: 'Utama', static_payload: buildStaticSample('BERESKONTEN') },
  }), env);
  assert.equal(addQris.status, 201);

  const webhookRes = await handleRequest(req('/api/merchant/webhooks', {
    method: 'POST', headers: sessionHeaders,
    body: { url: 'https://bereskonten.pages.dev/webhooks/qris-listener', events: ['payment.paid', 'payment.unmatched'] },
  }), env);
  assert.equal(webhookRes.status, 201);
  const webhook = await body(webhookRes);
  assert.match(webhook.secret, /^whsec_/);
  const storedEndpoint = env._db.prepare('SELECT * FROM webhook_endpoints').get();
  assert.match(storedEndpoint.secret_ciphertext, /^enc:v1:/);
  assert.equal(storedEndpoint.secret_ciphertext.includes(webhook.secret), false);

  const pairCodeRes = await handleRequest(req('/api/merchant/pair-code', {
    method: 'POST', headers: sessionHeaders, body: {},
  }), env);
  const pairCode = await body(pairCodeRes);
  const pairRes = await handleRequest(req('/v1/listener/pair', {
    method: 'POST', body: { code: pairCode.code, name: 'HP Merchant', appVersion: '1.0' },
  }), env);
  assert.equal(pairRes.status, 200);
  const paired = await body(pairRes);
  assert.ok(paired.deviceId);
  assert.ok(paired.deviceSecret);
  assert.ok(paired.config.packages.includes('com.gojek.gopaymerchant'));
  const storedDevice = env._db.prepare('SELECT * FROM devices').get();
  assert.match(storedDevice.secret_ciphertext, /^enc:v1:/);
  assert.equal(storedDevice.secret_ciphertext.includes(paired.deviceSecret), false);

  const invoiceRes = await handleRequest(req('/api/v2/invoices', {
    method: 'POST', headers: { 'x-api-key': registered.api_key, 'idempotency-key': 'order-1' },
    body: { amount: 9900, description: 'Starter', reference_id: 'order-1' },
  }), env);
  assert.equal(invoiceRes.status, 201);
  const invoice = await body(invoiceRes);
  assert.ok(invoice.unique_code >= 1 && invoice.unique_code < 1000 && invoice.unique_code % 100 !== 0);
  assert.equal(invoice.payable, 9900 + invoice.unique_code);
  assert.equal(verifyQrisCrc(invoice.qr_string), true);

  const duplicateInvoiceRes = await handleRequest(req('/api/v2/invoices', {
    method: 'POST', headers: { 'x-api-key': registered.api_key, 'idempotency-key': 'order-1' },
    body: { amount: 9900, description: 'Starter', reference_id: 'order-1' },
  }), env);
  assert.equal((await body(duplicateInvoiceRes)).id, invoice.id);

  const eventBody = JSON.stringify({
    events: [{
      id: 'notif-1', pkg: 'com.gojek.gopaymerchant', title: 'Pembayaran diterima',
      text: `Pembayaran diterima Rp${invoice.payable.toLocaleString('id-ID')}`,
      postedAt: Date.now(),
    }],
  });
  const ts = String(Math.floor(Date.now() / 1000));
  const secretBytes = Buffer.from(paired.deviceSecret.replace(/-/g, '+').replace(/_/g, '/'), 'base64');
  const signature = createHmac('sha256', secretBytes)
    .update(`${ts}\nPOST\n/v1/listener/events\n${eventBody}`).digest('hex');
  const deviceHeaders = { 'x-kq-device': paired.deviceId, 'x-kq-timestamp': ts, 'x-kq-signature': signature };
  const eventRes = await handleRequest(req('/v1/listener/events', {
    method: 'POST', headers: deviceHeaders, body: eventBody,
  }), env);
  assert.equal(eventRes.status, 200);
  assert.equal((await body(eventRes)).results[0].outcome, 'paid');

  const replay = await handleRequest(req('/v1/listener/events', {
    method: 'POST', headers: deviceHeaders, body: eventBody,
  }), env);
  assert.equal(replay.status, 401);

  const paidRes = await handleRequest(req(`/api/v2/invoices/${invoice.id}`, {
    headers: { 'x-api-key': registered.api_key },
  }), env);
  assert.equal((await body(paidRes)).status, 'paid');

  let delivered;
  await runScheduled(env, async (url, init) => {
    delivered = { url, init };
    return new Response('ok', { status: 200 });
  });
  assert.equal(delivered.url, 'https://bereskonten.pages.dev/webhooks/qris-listener');
  const payload = JSON.parse(delivered.init.body);
  assert.equal(payload.type, 'payment.paid');
  assert.equal(payload.data.invoice.payable, invoice.payable);
  const expected = createHmac('sha256', Buffer.from(webhook.secret.slice(6), 'base64'))
    .update(`${payload.id}.${delivered.init.headers['webhook-timestamp']}.${delivered.init.body}`)
    .digest('base64');
  assert.equal(delivered.init.headers['webhook-signature'], `v1,${expected}`);
  assert.equal(env._db.prepare('SELECT status FROM webhook_deliveries').get().status, 'delivered');
});

test('tanpa login hanya daftar masuk, panel merchant tidak dikirim, backend 401', async () => {
  const env = makeEnv();
  const home = await handleRequest(req('/'), env);
  assert.equal(home.status, 200);
  const html = await home.text();
  assert.match(html, /Daftar merchant pertama/);
  assert.match(html, /<h2>Masuk<\/h2>/);
  assert.doesNotMatch(html, /QRIS merchant|Pairing HP|<h2>Webhook<\/h2>|Payload QRIS|qrisPayload|pairCode\(\)|addWebhook\(\)/);

  for (const [path, payload] of [
    ['/api/merchant/qris', { label: 'X', static_payload: buildStaticSample() }],
    ['/api/merchant/pair-code', {}],
    ['/api/merchant/webhooks', { url: 'https://bereskonten.pages.dev/webhooks/qris-listener' }],
    ['/api/merchant/session/csrf', {}],
  ]) {
    const res = await handleRequest(req(path, { method: 'POST', body: payload }), env);
    assert.equal(res.status, 401, path);
    assert.equal((await body(res)).code, 'login_required', path);
  }
  const me = await handleRequest(req('/api/merchant/me'), env);
  assert.equal(me.status, 401);
  assert.equal((await body(me)).code, 'login_required');

  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(register.status, 201);
  const cookie = register.headers.get('set-cookie').split(';')[0];

  const dash = await handleRequest(req('/', { headers: { cookie } }), env);
  const dashHtml = await dash.text();
  assert.match(dashHtml, /QRIS merchant/);
  assert.match(dashHtml, /Pairing HP/);
  assert.match(dashHtml, /<h2>Webhook<\/h2>/);
  assert.doesNotMatch(dashHtml, /Daftar merchant pertama/);

  // Refresh CSRF setelah reload: wajib same-origin, token baru bisa dipakai.
  const cross = await handleRequest(req('/api/merchant/session/csrf', {
    method: 'POST', headers: { cookie, origin: 'https://jahat.example.test' }, body: {},
  }), env);
  assert.equal(cross.status, 403);
  const refresh = await handleRequest(req('/api/merchant/session/csrf', {
    method: 'POST', headers: { cookie, origin: 'https://qris.example.test' }, body: {},
  }), env);
  assert.equal(refresh.status, 200);
  const { csrf_token } = await body(refresh);
  assert.ok(csrf_token);
  const pair = await handleRequest(req('/api/merchant/pair-code', {
    method: 'POST', headers: { cookie, 'x-csrf-token': csrf_token }, body: {},
  }), env);
  assert.equal(pair.status, 201);
});

test('semua tombol terpasang ke aksi backend yang benar', async () => {
  const env = makeEnv();
  const authHtml = await (await handleRequest(req('/'), env)).text();
  // Daftar + Masuk: form submit (Enter ikut jalan), bukan onclick global.
  assert.match(authHtml, /id="registerForm"/);
  assert.match(authHtml, /id="registerButton" type="submit">Daftar</);
  assert.match(authHtml, /id="loginForm"/);
  assert.match(authHtml, /id="loginButton" type="submit">Masuk</);
  assert.match(authHtml, /\$\('registerForm'\)\.addEventListener\('submit'/);
  assert.match(authHtml, /\$\('loginForm'\)\.addEventListener\('submit'/);
  assert.match(authHtml, /\/api\/merchant\/register/);
  assert.match(authHtml, /\/api\/merchant\/login/);
  assert.doesNotMatch(authHtml, /onclick=/);

  // Aksi Daftar.
  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(register.status, 201);
  const registered = await body(register);
  let cookie = register.headers.get('set-cookie').split(';')[0];

  const dashHtml = await (await handleRequest(req('/', { headers: { cookie } }), env)).text();
  for (const id of ['addQrisButton', 'loadButton', 'pairButton', 'webhookButton', 'logoutButton']) {
    assert.match(dashHtml, new RegExp(`id="${id}"[^>]*disabled`), id);
  }
  assert.match(dashHtml, /id="qrisForm"/);
  assert.match(dashHtml, /id="webhookForm"/);
  assert.doesNotMatch(dashHtml, /onclick=/);
  for (const endpoint of ['/api/merchant/qris', '/api/merchant/pair-code', '/api/merchant/webhooks', '/api/merchant/logout', '/api/merchant/session/csrf']) {
    assert.ok(dashHtml.includes(endpoint), endpoint);
  }

  // Sesi hasil reload: refresh CSRF lalu semua aksi dashboard.
  const refresh = await handleRequest(req('/api/merchant/session/csrf', {
    method: 'POST', headers: { cookie, origin: 'https://qris.example.test' }, body: {},
  }), env);
  const { csrf_token } = await body(refresh);
  const headers = { cookie, 'x-csrf-token': csrf_token };

  const addQris = await handleRequest(req('/api/merchant/qris', {
    method: 'POST', headers, body: { label: 'Utama', static_payload: buildStaticSample('BERESKONTEN') },
  }), env);
  assert.equal(addQris.status, 201);

  // Muat data: kelima endpoint yang dibaca tombol Muat data.
  for (const path of ['/api/merchant/me', '/api/merchant/qris', '/api/merchant/devices', '/api/merchant/webhooks', '/api/merchant/invoices']) {
    const res = await handleRequest(req(path, { headers: { cookie } }), env);
    assert.equal(res.status, 200, path);
  }

  const pair = await handleRequest(req('/api/merchant/pair-code', { method: 'POST', headers, body: {} }), env);
  assert.equal(pair.status, 201);
  assert.match((await body(pair)).code, /^[A-Z2-9]{8}$/);

  const webhook = await handleRequest(req('/api/merchant/webhooks', {
    method: 'POST', headers, body: { url: 'https://bereskonten.pages.dev/webhooks/qris-listener', events: ['payment.paid', 'payment.unmatched'] },
  }), env);
  assert.equal(webhook.status, 201);
  assert.match((await body(webhook)).secret, /^whsec_/);

  // Keluar: sesi benar-benar dicabut.
  const logout = await handleRequest(req('/api/merchant/logout', { method: 'POST', headers, body: {} }), env);
  assert.equal(logout.status, 200);
  const meAfterLogout = await handleRequest(req('/api/merchant/me', { headers: { cookie } }), env);
  assert.equal(meAfterLogout.status, 401);
  assert.equal((await body(meAfterLogout)).code, 'login_required');
  const homeAfterLogout = await (await handleRequest(req('/', { headers: { cookie } }), env)).text();
  assert.match(homeAfterLogout, /Daftar merchant pertama/);
  assert.doesNotMatch(homeAfterLogout, /QRIS merchant/);

  // Aksi Masuk: kata sandi salah ditolak, benar memberi sesi baru.
  const wrong = await handleRequest(req('/api/merchant/login', {
    method: 'POST', body: { email: 'owner@example.test', password: 'salah-total-123' },
  }), env);
  assert.equal(wrong.status, 401);
  assert.equal((await body(wrong)).code, 'login_invalid');
  const login = await handleRequest(req('/api/merchant/login', {
    method: 'POST', body: { email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(login.status, 200);
  cookie = login.headers.get('set-cookie').split(';')[0];
  const dashAfterLogin = await (await handleRequest(req('/', { headers: { cookie } }), env)).text();
  assert.match(dashAfterLogin, /QRIS merchant/);
  assert.doesNotMatch(dashAfterLogin, /Daftar merchant pertama/);
  assert.ok(registered.api_key);
});

test('tanpa encryption key pairing gagal jujur dan health tetap terbaca', async () => {
  const env = makeEnv();
  delete env.QRIS_SECRET_ENCRYPTION_KEY;
  const health = await handleRequest(req('/healthz'), env);
  assert.equal(health.status, 200);
  assert.equal((await body(health)).encryption_configured, false);
  const pair = await handleRequest(req('/v1/listener/pair', { method: 'POST', body: { code: 'ABCDEFGH' } }), env);
  assert.equal(pair.status, 503);
  assert.equal((await body(pair)).code, 'encryption_not_configured');
  assert.equal(typeof worker.fetch, 'function');
  assert.equal(typeof worker.scheduled, 'function');
});
