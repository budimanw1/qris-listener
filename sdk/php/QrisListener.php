<?php
/**
 * SDK PHP untuk QRIS Listener Merchant API v2 (satu berkas, tanpa dependensi).
 *
 * Contoh:
 *   $qris = new QrisListener('https://qris.example.id', getenv('QRIS_API_KEY'));
 *   $inv = $qris->createInvoice(50000, 'Topup user #123', 'INV-1001');
 *   // tampilkan QR dari $inv['qr_string'] atau arahkan ke $inv['pay_url']
 *
 * Webhook:
 *   $event = QrisListener::verifyWebhook(getenv('QRIS_WEBHOOK_SECRET'),
 *       getallheaders(), file_get_contents('php://input'));
 *   if ($event['type'] === 'payment.paid') { ... }
 */
class QrisListenerException extends Exception
{
    public int $status;
    public string $errorCode;

    public function __construct(int $status, string $errorCode, string $message)
    {
        parent::__construct($message, $status);
        $this->status = $status;
        $this->errorCode = $errorCode;
    }
}

class QrisListener
{
    private string $baseUrl;
    private string $apiKey;

    public function __construct(string $baseUrl, string $apiKey)
    {
        $this->baseUrl = rtrim($baseUrl, '/');
        $this->apiKey = $apiKey;
    }

    private function request(string $method, string $path, ?array $body = null,
                             array $extraHeaders = []): array
    {
        $ch = curl_init($this->baseUrl . $path);
        $headers = ['Authorization: Bearer ' . $this->apiKey,
                    'Content-Type: application/json'];
        foreach ($extraHeaders as $k => $v) {
            $headers[] = "$k: $v";
        }
        curl_setopt_array($ch, [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_CUSTOMREQUEST => $method,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_TIMEOUT => 40,
        ]);
        if ($body !== null) {
            curl_setopt($ch, CURLOPT_POSTFIELDS, json_encode($body));
        }
        $raw = curl_exec($ch);
        if ($raw === false) {
            throw new QrisListenerException(0, 'network_error', curl_error($ch));
        }
        $status = curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        curl_close($ch);
        $data = json_decode($raw, true) ?? [];
        if ($status >= 400) {
            throw new QrisListenerException(
                $status, $data['code'] ?? 'unknown',
                $data['detail'] ?? ($data['title'] ?? "HTTP $status"));
        }
        return $data;
    }

    public function createInvoice(int $amount, string $description = '',
                                  ?string $referenceId = null,
                                  ?string $idempotencyKey = null,
                                  array $options = []): array
    {
        $body = array_merge(['amount' => $amount, 'description' => $description],
                            $options);
        if ($referenceId !== null) {
            $body['reference_id'] = $referenceId;
        }
        $headers = [];
        if ($idempotencyKey !== null) {
            $headers['Idempotency-Key'] = $idempotencyKey;
        }
        return $this->request('POST', '/api/v2/invoices', $body, $headers);
    }

    public function getInvoice(string $id): array
    {
        return $this->request('GET', '/api/v2/invoices/' . urlencode($id));
    }

    public function listInvoices(array $params = []): array
    {
        $qs = $params ? '?' . http_build_query($params) : '';
        return $this->request('GET', '/api/v2/invoices' . $qs);
    }

    public function cancelInvoice(string $id): array
    {
        return $this->request('POST', '/api/v2/invoices/' . urlencode($id) . '/cancel', []);
    }

    /** Hanya API key mode uji. */
    public function simulateInvoice(string $id): array
    {
        return $this->request('POST', '/api/v2/invoices/' . urlencode($id) . '/simulate', []);
    }

    public function listQris(): array
    {
        return $this->request('GET', '/api/v2/qris')['data'] ?? [];
    }

    public function listDevices(): array
    {
        return $this->request('GET', '/api/v2/devices')['data'] ?? [];
    }

    /** Satu halaman event setelah kursor. Balikan: ['events'=>…, 'next'=>…] */
    public function listEvents(?string $after = null, array $types = [],
                               int $wait = 0): array
    {
        $params = ['wait' => $wait];
        if ($after !== null) {
            $params['after'] = $after;
        }
        if ($types) {
            $params['types'] = implode(',', $types);
        }
        return $this->request('GET', '/api/v2/events?' . http_build_query($params));
    }

    /**
     * Generator long-poll: hasilkan event terus-menerus.
     *   foreach ($qris->events(['payment.paid']) as $event) { ... }
     */
    public function events(array $types = [], ?string $after = null): Generator
    {
        $cursor = $after;
        while (true) {
            $page = $this->listEvents($cursor, $types, 30);
            foreach ($page['events'] as $event) {
                yield $event;
            }
            $cursor = $page['next'] ?? $cursor;
        }
    }

    /**
     * Verifikasi webhook Standard Webhooks. Balikan payload ter-decode.
     * Lempar QrisListenerException bila tanda tangan tidak sah / basi.
     */
    public static function verifyWebhook(string $secret, array $headers,
                                         string $rawBody): array
    {
        $h = [];
        foreach ($headers as $k => $v) {
            $h[strtolower($k)] = $v;
        }
        $id = $h['webhook-id'] ?? '';
        $ts = $h['webhook-timestamp'] ?? '';
        if (!ctype_digit((string)$ts) || abs(time() - (int)$ts) > 300) {
            throw new QrisListenerException(403, 'stale', 'webhook-timestamp basi');
        }
        $key = base64_decode(str_replace('whsec_', '', $secret));
        if ($key === false) {
            $key = $secret;
        }
        $expected = 'v1,' . base64_encode(
            hash_hmac('sha256', "$id.$ts.$rawBody", $key, true));
        foreach (explode(' ', $h['webhook-signature'] ?? '') as $sig) {
            if (hash_equals($expected, $sig)) {
                return json_decode($rawBody, true) ?? [];
            }
        }
        throw new QrisListenerException(403, 'bad_signature', 'tanda tangan tidak sah');
    }
}
