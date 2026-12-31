import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { createHmac } from 'node:crypto';
import worker, { buildStaticSample, cleanText, extractAmount, handleRequest, makeDynamicQris, rateLimit, runScheduled, validateWebhookUrl, verifyQrisCrc } from '../src/index.js';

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

// ---------- Regresi audit ----------
let signCounter = 0;
async function setupMerchant(env) {
  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(register.status, 201);
  const registered = await body(register);
  const cookie = register.headers.get('set-cookie').split(';')[0];
  const sessionHeaders = { cookie, 'x-csrf-token': registered.csrf_token };
  const addQris = await handleRequest(req('/api/merchant/qris', {
    method: 'POST', headers: sessionHeaders,
    body: { label: 'Utama', static_payload: buildStaticSample('BERESKONTEN') },
  }), env);
  assert.equal(addQris.status, 201);
  const webhookRes = await handleRequest(req('/api/merchant/webhooks', {
    method: 'POST', headers: sessionHeaders,
    body: {
      url: 'https://bereskonten.pages.dev/webhooks/qris-listener',
      events: ['payment.paid', 'payment.expired', 'payment.cancelled', 'payment.unmatched', 'device.online', 'device.offline'],
    },
  }), env);
  assert.equal(webhookRes.status, 201);
  const pairCode = await body(await handleRequest(req('/api/merchant/pair-code', {
    method: 'POST', headers: sessionHeaders, body: {},
  }), env));
  const pairRes = await handleRequest(req('/v1/listener/pair', {
    method: 'POST', body: { code: pairCode.code, name: 'HP Merchant', appVersion: '1.0' },
  }), env);
  assert.equal(pairRes.status, 200);
  const paired = await body(pairRes);
  return { registered, cookie, sessionHeaders, paired };
}
async function createInvoiceApi(env, apiKey, amount, extra = {}) {
  const res = await handleRequest(req('/api/v2/invoices', {
    method: 'POST', headers: { 'x-api-key': apiKey }, body: { amount, ...extra },
  }), env);
  assert.equal(res.status, 201);
  return body(res);
}
async function sendEvent(env, paired, ev) {
  const eventBody = JSON.stringify({ events: [ev] });
  const ts = String(Math.floor(Date.now() / 1000) + (++signCounter));
  const secretBytes = Buffer.from(paired.deviceSecret.replace(/-/g, '+').replace(/_/g, '/'), 'base64');
  const signature = createHmac('sha256', secretBytes)
    .update(`${ts}\nPOST\n/v1/listener/events\n${eventBody}`).digest('hex');
  const res = await handleRequest(req('/v1/listener/events', {
    method: 'POST',
    headers: { 'x-kq-device': paired.deviceId, 'x-kq-timestamp': ts, 'x-kq-signature': signature },
    body: eventBody,
  }), env);
  assert.equal(res.status, 200);
  return (await body(res)).results[0];
}
const notif = (id, payable, postedAt = Date.now()) => ({
  id, pkg: 'com.gojek.gopaymerchant', title: 'Pembayaran diterima',
  text: `Pembayaran diterima Rp${payable.toLocaleString('id-ID')}`, postedAt,
});
const count = (env, sql, ...args) => env._db.prepare(sql).get(...args).n;

test('regresi: payable paid/cancelled dikarantina 24 jam, postedAt wajib >= created_at', async () => {
  const env = makeEnv();
  const { registered, paired } = await setupMerchant(env);
  const inv1 = await createInvoiceApi(env, registered.api_key, 9900);
  assert.equal((await sendEvent(env, paired, notif('karantina-1', inv1.payable))).outcome, 'paid');
  const inv2 = await createInvoiceApi(env, registered.api_key, 9900);
  assert.notEqual(inv2.payable, inv1.payable, 'payable paid tidak langsung dipakai ulang');
  const cancel = await handleRequest(req(`/api/v2/invoices/${inv2.id}/cancel`, {
    method: 'POST', headers: { 'x-api-key': registered.api_key }, body: {},
  }), env);
  assert.equal(cancel.status, 200);
  const inv3 = await createInvoiceApi(env, registered.api_key, 9900);
  assert.notEqual(inv3.payable, inv1.payable);
  assert.notEqual(inv3.payable, inv2.payable, 'payable cancelled tidak langsung dipakai ulang');
  // Setelah karantina lewat, kode terkecil boleh dipakai lagi.
  const old = Date.now() - 25 * 3600 * 1000;
  env._db.prepare('UPDATE invoices SET paid_at=?,status_changed_at=? WHERE id=?').run(old, old, inv1.id);
  env._db.prepare('UPDATE invoices SET status_changed_at=? WHERE id=?').run(old, inv2.id);
  const inv4 = await createInvoiceApi(env, registered.api_key, 9900);
  assert.equal(inv4.payable, inv1.payable);

  // Notifikasi yang muncul sebelum invoice dibuat tidak boleh membayarnya.
  const inv5 = await createInvoiceApi(env, registered.api_key, 20000);
  const early = await sendEvent(env, paired, notif('posted-awal', inv5.payable, Date.now() - 3600 * 1000));
  assert.equal(early.outcome, 'unmatched');
  const noPosted = notif('posted-hilang', inv5.payable);
  delete noPosted.postedAt;
  assert.equal((await sendEvent(env, paired, noPosted)).outcome, 'unmatched');
  assert.equal(env._db.prepare('SELECT status FROM invoices WHERE id=?').get(inv5.id).status, 'pending');
  assert.equal((await sendEvent(env, paired, notif('posted-benar', inv5.payable))).outcome, 'paid');
});

test('regresi: retry event memastikan webhook paid ada, race duplikat tanpa unmatched', async () => {
  const env = makeEnv();
  const { registered, paired } = await setupMerchant(env);
  const inv1 = await createInvoiceApi(env, registered.api_key, 9900);
  assert.equal((await sendEvent(env, paired, notif('retry-1', inv1.payable))).outcome, 'paid');
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'", inv1.id), 1);
  // Simulasi crash setelah paid sebelum delivery/api_event tercatat.
  env._db.prepare("DELETE FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'").run(inv1.id);
  env._db.prepare("DELETE FROM api_events WHERE type='payment.paid'").run();
  assert.equal((await sendEvent(env, paired, notif('retry-1', inv1.payable))).outcome, 'paid');
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'", inv1.id), 1);
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM api_events WHERE type='payment.paid'"), 1);
  // Retry berikutnya tidak menggandakan.
  assert.equal((await sendEvent(env, paired, notif('retry-1', inv1.payable))).outcome, 'paid');
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'", inv1.id), 1);

  // Simulasi baris event pihak kalah race: unmatched, padahal invoice
  // paid oleh event yang sama. Retry harus mengoreksi, bukan unmatched.
  const inv2 = await createInvoiceApi(env, registered.api_key, 15000);
  assert.equal((await sendEvent(env, paired, notif('race-1', inv2.payable))).outcome, 'paid');
  env._db.prepare("UPDATE events SET outcome='unmatched',invoice_id=NULL WHERE id LIKE '%:race-1'").run();
  env._db.prepare('DELETE FROM webhook_deliveries WHERE invoice_id=?').run(inv2.id);
  env._db.prepare("DELETE FROM api_events WHERE type='payment.paid' AND data LIKE ?").run(`%${inv2.id}%`);
  const unmatchedBefore = count(env, "SELECT COUNT(*) AS n FROM api_events WHERE type='payment.unmatched'");
  assert.equal((await sendEvent(env, paired, notif('race-1', inv2.payable))).outcome, 'paid');
  const row = env._db.prepare("SELECT outcome,invoice_id FROM events WHERE id LIKE '%:race-1'").get();
  assert.equal(row.outcome, 'paid');
  assert.equal(row.invoice_id, inv2.id);
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'", inv2.id), 1);
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM api_events WHERE type='payment.unmatched'"), unmatchedBefore);

  // Duplikat bersamaan: keduanya paid, tepat satu delivery paid.
  const inv3 = await createInvoiceApi(env, registered.api_key, 17000);
  const results = await Promise.all([
    sendEvent(env, paired, notif('race-2', inv3.payable)),
    sendEvent(env, paired, notif('race-2', inv3.payable)),
  ]);
  assert.deepEqual(results.map((r) => r.outcome).sort(), ['paid', 'paid']);
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM webhook_deliveries WHERE invoice_id=? AND event_type='payment.paid'", inv3.id), 1);
  assert.equal(count(env, "SELECT COUNT(*) AS n FROM api_events WHERE type='payment.unmatched'"), unmatchedBefore);
});

test('regresi: rate limit atomik, register terbatas, SETUP_TOKEN bootstrap', async () => {
  const env = makeEnv();
  await handleRequest(req('/healthz'), env);
  const settled = await Promise.allSettled(
    Array.from({ length: 20 }, () => rateLimit(env, 'test:atomic', 5, 60 * 1000)),
  );
  assert.equal(settled.filter((r) => r.status === 'fulfilled').length, 5);
  const rejected = settled.filter((r) => r.status === 'rejected');
  assert.equal(rejected.length, 15);
  assert.ok(rejected.every((r) => r.reason.status === 429));

  const setupEnv = makeEnv();
  setupEnv.SETUP_TOKEN = 'kode-setup-tes';
  const authHtml = await (await handleRequest(req('/'), setupEnv)).text();
  assert.match(authHtml, /id="regSetupToken"/);
  const noToken = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), setupEnv);
  assert.equal(noToken.status, 403);
  assert.equal((await body(noToken)).code, 'setup_token_invalid');
  const wrongToken = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat', setup_token: 'salah' },
  }), setupEnv);
  assert.equal(wrongToken.status, 403);
  const withToken = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat', setup_token: 'kode-setup-tes' },
  }), setupEnv);
  assert.equal(withToken.status, 201);
  const second = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'Lain', email: 'lain@example.test', password: 'kata-sandi-kuat', setup_token: 'kode-setup-tes' },
  }), setupEnv);
  assert.equal(second.status, 403);
  assert.equal((await body(second)).code, 'registration_closed');

  // Login: 5 percobaan salah, berikutnya 429.
  for (let i = 0; i < 5; i++) {
    const res = await handleRequest(req('/api/merchant/login', {
      method: 'POST', body: { email: 'owner@example.test', password: 'salah-total-123' },
    }), setupEnv);
    assert.equal(res.status, 401);
  }
  const limited = await handleRequest(req('/api/merchant/login', {
    method: 'POST', body: { email: 'owner@example.test', password: 'salah-total-123' },
  }), setupEnv);
  assert.equal(limited.status, 429);
  assert.equal((await body(limited)).code, 'rate_limited');

  // Register selalu rate-limited walau pendaftaran dibuka.
  const openEnv = makeEnv();
  openEnv.ALLOW_REGISTRATION = '1';
  for (let i = 0; i < 5; i++) {
    const res = await handleRequest(req('/api/merchant/register', {
      method: 'POST', body: { name: `Merchant ${i}`, email: `m${i}@example.test`, password: 'kata-sandi-kuat' },
    }), openEnv);
    assert.equal(res.status, 201);
  }
  const sixth = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'Merchant 6', email: 'm6@example.test', password: 'kata-sandi-kuat' },
  }), openEnv);
  assert.equal(sixth.status, 429);
  assert.equal((await body(sixth)).code, 'rate_limited');

  // Pairing memakai rate limit yang sama: jendela penuh -> 429.
  const pairEnv = makeEnv();
  await setupMerchant(pairEnv);
  const windowStart = Math.floor(Date.now() / (5 * 60 * 1000)) * (5 * 60 * 1000);
  pairEnv._db.prepare(`INSERT INTO rate_limits(key,window_start,count) VALUES('pair:unknown',?,20)
    ON CONFLICT(key) DO UPDATE SET window_start=excluded.window_start,count=20`).run(windowStart);
  const pairLimited = await handleRequest(req('/v1/listener/pair', {
    method: 'POST', body: { code: 'ABCDEFGH' },
  }), pairEnv);
  assert.equal(pairLimited.status, 429);
});

test('regresi: scheduled tidak terblokir delivery rusak dan fetch webhook timeout', async () => {
  const env = makeEnv();
  const { registered, paired } = await setupMerchant(env);
  const inv = await createInvoiceApi(env, registered.api_key, 9900);
  assert.equal((await sendEvent(env, paired, notif('sched-1', inv.payable))).outcome, 'paid');
  env._db.prepare("DELETE FROM webhook_deliveries WHERE event_type!='payment.paid'").run();
  const merchantId = env._db.prepare('SELECT id FROM merchants').get().id;
  const endpointId = env._db.prepare('SELECT id FROM webhook_endpoints').get().id;
  const url = 'https://bereskonten.pages.dev/webhooks/qris-listener';
  env._db.prepare(`INSERT INTO webhook_endpoints(id,merchant_id,url,secret_ciphertext,events,created_at)
    VALUES('badendpoint',?,?,'enc:v1:AA:AA','*',1)`).run(merchantId, url);
  env._db.prepare(`INSERT INTO webhook_deliveries(id,merchant_id,endpoint_id,invoice_id,event_type,url,payload,status,next_retry_at,created_at)
    VALUES('badpayload',?,?,NULL,'payment.paid',?,'bukan-json','pending',1,1)`).run(merchantId, endpointId, url);
  env._db.prepare(`INSERT INTO webhook_deliveries(id,merchant_id,endpoint_id,invoice_id,event_type,url,payload,status,next_retry_at,created_at)
    VALUES('baddecrypt',?,?,'badendpoint' IS NULL,'payment.paid',?,'{"id":"evt_bad"}','pending',2,2)`).run(merchantId, 'badendpoint', url);
  env._db.prepare('UPDATE webhook_deliveries SET next_retry_at=3 WHERE invoice_id=?').run(inv.id);
  let calls = 0;
  await runScheduled(env, async () => { calls++; return new Response('ok', { status: 200 }); });
  assert.equal(calls, 1, 'hanya delivery sehat yang di-fetch');
  assert.equal(env._db.prepare('SELECT status FROM webhook_deliveries WHERE invoice_id=?').get(inv.id).status, 'delivered');
  const badPayload = env._db.prepare("SELECT status,attempts,error FROM webhook_deliveries WHERE id='badpayload'").get();
  assert.deepEqual({ ...badPayload }, { status: 'pending', attempts: 1, error: 'payload_invalid' });
  const badDecrypt = env._db.prepare("SELECT status,attempts,error FROM webhook_deliveries WHERE id='baddecrypt'").get();
  assert.equal(badDecrypt.status, 'pending');
  assert.equal(badDecrypt.attempts, 1);
  assert.equal(badDecrypt.error, 'secret_decrypt_failed');

  const timeoutEnv = makeEnv();
  timeoutEnv.WEBHOOK_TIMEOUT_MS = 50;
  const setup = await setupMerchant(timeoutEnv);
  const inv2 = await createInvoiceApi(timeoutEnv, setup.registered.api_key, 9900);
  assert.equal((await sendEvent(timeoutEnv, setup.paired, notif('sched-2', inv2.payable))).outcome, 'paid');
  timeoutEnv._db.prepare("DELETE FROM webhook_deliveries WHERE event_type!='payment.paid'").run();
  await runScheduled(timeoutEnv, (u, init) => new Promise((_, reject) => {
    init.signal.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })));
  }));
  let row = timeoutEnv._db.prepare('SELECT status,attempts,error FROM webhook_deliveries WHERE invoice_id=?').get(inv2.id);
  assert.deepEqual({ ...row }, { status: 'pending', attempts: 1, error: 'webhook_timeout' });
  // Fetch yang mengabaikan signal pun tidak menggantung scheduled.
  timeoutEnv._db.prepare('UPDATE webhook_deliveries SET next_retry_at=1 WHERE invoice_id=?').run(inv2.id);
  await runScheduled(timeoutEnv, () => new Promise(() => {}));
  row = timeoutEnv._db.prepare('SELECT status,attempts,error FROM webhook_deliveries WHERE invoice_id=?').get(inv2.id);
  assert.deepEqual({ ...row }, { status: 'pending', attempts: 2, error: 'webhook_timeout' });
});

test('regresi: URL webhook IPv6 literal benar, fda.gov diterima', async () => {
  for (const bad of [
    'https://[::1]/hook', 'https://[fd00::1]/hook', 'https://[fc00::1]/hook',
    'https://[fe80::1]/hook', 'https://[fe90::1]/hook', 'https://[::]/hook',
    'https://[::ffff:127.0.0.1]/hook', 'https://[::ffff:10.0.0.1]/hook',
    'https://[::ffff:192.168.1.1]/hook', 'https://127.0.0.1/hook',
    'https://192.168.1.1/hook', 'https://localhost/hook', 'https://localhost./hook',
    'http://example.com/hook',
  ]) {
    assert.throws(() => validateWebhookUrl(bad), (e) => e.code === 'webhook_url_invalid', bad);
  }
  for (const good of [
    'https://fda.gov/hook', 'https://fc.example.com/hook',
    'https://[2001:4860:4860::8888]/hook', 'https://[::ffff:8.8.8.8]/hook',
    'https://bereskonten.pages.dev/webhooks/qris-listener',
  ]) {
    assert.equal(validateWebhookUrl(good), new URL(good).toString(), good);
  }
  const env = makeEnv();
  const { sessionHeaders } = await setupMerchant(env);
  const badRes = await handleRequest(req('/api/merchant/webhooks', {
    method: 'POST', headers: sessionHeaders, body: { url: 'https://[::1]/hook' },
  }), env);
  assert.equal(badRes.status, 400);
  const goodRes = await handleRequest(req('/api/merchant/webhooks', {
    method: 'POST', headers: sessionHeaders, body: { url: 'https://fda.gov/hook' },
  }), env);
  assert.equal(goodRes.status, 201);
});

test('regresi: invoice tanpa QRIS ditolak, emoji utuh, dashboard pulih dan semua event', async () => {
  const env = makeEnv();
  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'BeresKonten', email: 'owner@example.test', password: 'kata-sandi-kuat' },
  }), env);
  assert.equal(register.status, 201);
  const registered = await body(register);
  const cookie = register.headers.get('set-cookie').split(';')[0];
  const noQris = await handleRequest(req('/api/v2/invoices', {
    method: 'POST', headers: { 'x-api-key': registered.api_key }, body: { amount: 9900 },
  }), env);
  assert.equal(noQris.status, 409);
  assert.equal((await body(noQris)).code, 'qris_not_configured');
  assert.equal(count(env, 'SELECT COUNT(*) AS n FROM invoices'), 0);

  assert.equal(cleanText('Halo 😀🇮🇩', 100), 'Halo 😀🇮🇩');
  assert.equal(cleanText('a\uD800b\uDC00c', 100), 'a\uFFFDb\uFFFDc');
  assert.equal(cleanText('a😀b', 2), 'a😀');

  const sessionHeaders = { cookie, 'x-csrf-token': registered.csrf_token };
  await handleRequest(req('/api/merchant/qris', {
    method: 'POST', headers: sessionHeaders,
    body: { label: 'Utama', static_payload: buildStaticSample('BERESKONTEN') },
  }), env);
  const inv = await createInvoiceApi(env, registered.api_key, 9900, { description: 'Kopi 😀🇮🇩' });
  assert.equal(inv.description, 'Kopi 😀🇮🇩');
  assert.ok(inv.qr_string);

  const dashHtml = await (await handleRequest(req('/', { headers: { cookie } }), env)).text();
  assert.match(dashHtml, /events:\['payment\.paid','payment\.expired','payment\.cancelled','payment\.unmatched','device\.online','device\.offline'\]/);
  assert.match(dashHtml, /Promise\.allSettled/);
  assert.match(dashHtml, /gagal_dimuat/);
  assert.match(dashHtml, /finally\{if\(csrf\)setReady\(true\)\}/);
});

test('regresi audit: body cap streaming, cap webhook atomik, idempotency bersamaan', async () => {
  const env = makeEnv();
  const register = await handleRequest(req('/api/merchant/register', {
    method: 'POST', body: { name: 'Audit', email: 'audit@example.test', password: 'kata-sandi-kuat' },
  }), env);
  const registered = await body(register);
  const cookie = register.headers.get('set-cookie').split(';')[0];
  const sessionHeaders = { cookie, 'x-csrf-token': registered.csrf_token };

  const tooBig = await handleRequest(req('/api/merchant/login', {
    method: 'POST', body: JSON.stringify({ email: 'a@b.test', password: 'x'.repeat(70000) }),
  }), env);
  assert.equal(tooBig.status, 413);

  const hooks = await Promise.all(Array.from({ length: 8 }, (_, i) =>
    handleRequest(req('/api/merchant/webhooks', {
      method: 'POST', headers: sessionHeaders,
      body: { url: `https://example.com/hook-${i}`, events: ['payment.paid'] },
    }), env)));
  assert.equal(hooks.filter((r) => r.status === 201).length, 5);
  assert.equal(env._db.prepare('SELECT COUNT(*) n FROM webhook_endpoints').get().n, 5);

  await handleRequest(req('/api/merchant/qris', {
    method: 'POST', headers: sessionHeaders,
    body: { label: 'Utama', static_payload: buildStaticSample('AUDIT') },
  }), env);
  const invoices = await Promise.all([1, 2, 3].map(() =>
    handleRequest(req('/api/v2/invoices', {
      method: 'POST', headers: { 'x-api-key': registered.api_key, 'idempotency-key': 'order-race' },
      body: { amount: 9900, description: 'Starter' },
    }), env)));
  const ids = new Set();
  for (const res of invoices) { assert.equal(res.status, 201); ids.add((await body(res)).id); }
  assert.equal(ids.size, 1);
  assert.equal(env._db.prepare('SELECT COUNT(*) n FROM invoices').get().n, 1);
});
