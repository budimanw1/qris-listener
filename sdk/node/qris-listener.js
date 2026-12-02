'use strict';
/**
 * SDK Node.js untuk QRIS Listener Merchant API v2 (Node 18+, tanpa dependensi).
 *
 *   const { QrisListener } = require('./qris-listener');
 *   const qris = new QrisListener('https://qris.example.id', process.env.QRIS_API_KEY);
 *   const inv = await qris.createInvoice({ amount: 50000, referenceId: 'INV-1001' });
 *   for await (const event of qris.events({ types: ['payment.paid'] })) { ... }
 */
const crypto = require('node:crypto');

class QrisListenerError extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

class QrisListener {
  constructor(baseUrl, apiKey) {
    this.baseUrl = baseUrl.replace(/\/$/, '');
    this.apiKey = apiKey;
  }

  async request(method, path, body, extraHeaders = {}) {
    const res = await fetch(this.baseUrl + path, {
      method,
      headers: {
        Authorization: `Bearer ${this.apiKey}`,
        'Content-Type': 'application/json',
        ...extraHeaders,
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status >= 400) {
      throw new QrisListenerError(res.status, data.code || 'unknown',
        data.detail || data.title || `HTTP ${res.status}`);
    }
    return data;
  }

  createInvoice({ amount, description = '', referenceId, idempotencyKey, ...options } = {}) {
    const body = { amount, description, ...options };
    if (referenceId !== undefined) body.reference_id = referenceId;
    const headers = idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {};
    return this.request('POST', '/api/v2/invoices', body, headers);
  }

  getInvoice(id) {
    return this.request('GET', `/api/v2/invoices/${encodeURIComponent(id)}`);
  }

  listInvoices(params = {}) {
    const qs = new URLSearchParams(params).toString();
    return this.request('GET', `/api/v2/invoices${qs ? '?' + qs : ''}`);
  }

  cancelInvoice(id) {
    return this.request('POST', `/api/v2/invoices/${encodeURIComponent(id)}/cancel`, {});
  }

  /** Hanya API key mode uji. */
  simulateInvoice(id) {
    return this.request('POST', `/api/v2/invoices/${encodeURIComponent(id)}/simulate`, {});
  }

  async listQris() {
    return (await this.request('GET', '/api/v2/qris')).data || [];
  }

  async listDevices() {
    return (await this.request('GET', '/api/v2/devices')).data || [];
  }

  listEvents({ after, types = [], wait = 0 } = {}) {
    const params = { wait: String(wait) };
    if (after) params.after = after;
    if (types.length) params.types = types.join(',');
    return this.request('GET', `/api/v2/events?${new URLSearchParams(params)}`);
  }

  /** Async generator long-poll event. */
  async *events({ types = [], after = null } = {}) {
    let cursor = after;
    for (;;) {
      const page = await this.listEvents({ after: cursor, types, wait: 30 });
      for (const event of page.events) yield event;
      cursor = page.next ?? cursor;
    }
  }

  /**
   * Verifikasi webhook Standard Webhooks. Balikan payload ter-parse.
   * `rawBody` harus Buffer/string body mentah (bukan hasil parse JSON).
   */
  static verifyWebhook(secret, headers, rawBody) {
    const id = headers['webhook-id'] ?? '';
    const ts = headers['webhook-timestamp'] ?? '';
    if (!/^\d+$/.test(ts) || Math.abs(Date.now() / 1000 - Number(ts)) > 300) {
      throw new QrisListenerError(403, 'stale', 'webhook-timestamp basi');
    }
    const key = Buffer.from(secret.replace(/^whsec_/, ''), 'base64');
    const expected = 'v1,' + crypto.createHmac('sha256', key)
      .update(`${id}.${ts}.`).update(rawBody).digest('base64');
    for (const sig of (headers['webhook-signature'] ?? '').split(' ')) {
      if (sig.length === expected.length &&
          crypto.timingSafeEqual(Buffer.from(sig), Buffer.from(expected))) {
        return JSON.parse(rawBody.toString());
      }
    }
    throw new QrisListenerError(403, 'bad_signature', 'tanda tangan tidak sah');
  }
}

module.exports = { QrisListener, QrisListenerError };
