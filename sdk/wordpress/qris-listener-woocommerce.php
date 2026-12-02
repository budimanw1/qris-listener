<?php
/**
 * Plugin Name: QRIS Listener for WooCommerce
 * Description: Pembayaran QRIS dinamis via QRIS Listener (self-hosted). Pelanggan diarahkan ke halaman bayar; pesanan lunas otomatis via webhook.
 * Version: 0.1.0
 * Author: QRIS Listener
 * License: MIT
 */
if (!defined('ABSPATH')) {
    exit;
}

add_action('plugins_loaded', function () {
    if (!class_exists('WC_Payment_Gateway')) {
        return;
    }

    class WC_Gateway_QrisListener extends WC_Payment_Gateway
    {
        public function __construct()
        {
            $this->id = 'qris_listener';
            $this->method_title = 'QRIS Listener';
            $this->method_description = 'QRIS dinamis dengan konfirmasi otomatis (QRIS Listener).';
            $this->has_fields = false;
            $this->init_form_fields();
            $this->init_settings();
            $this->title = $this->get_option('title', 'QRIS');
            $this->description = $this->get_option('description', 'Bayar dengan QRIS (semua e-wallet & m-banking).');
            add_action('woocommerce_update_options_payment_gateways_' . $this->id,
                       [$this, 'process_admin_options']);
            add_action('woocommerce_api_qris_listener', [$this, 'handle_webhook']);
        }

        public function init_form_fields()
        {
            $this->form_fields = [
                'enabled' => ['title' => 'Aktif', 'type' => 'checkbox', 'default' => 'yes'],
                'title' => ['title' => 'Judul', 'type' => 'text', 'default' => 'QRIS'],
                'description' => ['title' => 'Deskripsi', 'type' => 'textarea',
                                  'default' => 'Bayar dengan QRIS (semua e-wallet & m-banking).'],
                'base_url' => ['title' => 'URL Server QRIS Listener', 'type' => 'text',
                               'description' => 'Contoh: https://qris.example.id'],
                'api_key' => ['title' => 'API Key', 'type' => 'password'],
                'webhook_secret' => ['title' => 'Secret Webhook (whsec_…)', 'type' => 'password',
                                     'description' => 'URL webhook: ' . home_url('/wc-api/qris_listener')],
            ];
        }

        public function process_payment($order_id)
        {
            $order = wc_get_order($order_id);
            $amount = (int) round($order->get_total());
            $response = wp_remote_post(rtrim($this->get_option('base_url'), '/') . '/api/v2/invoices', [
                'headers' => [
                    'Authorization' => 'Bearer ' . $this->get_option('api_key'),
                    'Content-Type' => 'application/json',
                    'Idempotency-Key' => 'wc-order-' . $order_id,
                ],
                'body' => wp_json_encode([
                    'amount' => $amount,
                    'description' => 'Order #' . $order->get_order_number(),
                    'reference_id' => (string) $order_id,
                ]),
                'timeout' => 20,
            ]);
            if (is_wp_error($response)) {
                wc_add_notice('Gagal membuat tagihan QRIS: ' . $response->get_error_message(), 'error');
                return ['result' => 'failure'];
            }
            $data = json_decode(wp_remote_retrieve_body($response), true);
            if (wp_remote_retrieve_response_code($response) !== 201 || empty($data['pay_url'])) {
                wc_add_notice('Gagal membuat tagihan QRIS.', 'error');
                return ['result' => 'failure'];
            }
            $order->update_meta_data('_qris_invoice_id', $data['id']);
            $order->update_status('on-hold', 'Menunggu pembayaran QRIS.');
            $order->save();
            return ['result' => 'success', 'redirect' => $data['pay_url']];
        }

        public function handle_webhook()
        {
            $body = file_get_contents('php://input');
            $secret = $this->get_option('webhook_secret');
            $id = $_SERVER['HTTP_WEBHOOK_ID'] ?? '';
            $ts = $_SERVER['HTTP_WEBHOOK_TIMESTAMP'] ?? '';
            $key = base64_decode(str_replace('whsec_', '', $secret));
            $expected = 'v1,' . base64_encode(hash_hmac('sha256', "$id.$ts.$body", $key, true));
            $ok = false;
            foreach (explode(' ', $_SERVER['HTTP_WEBHOOK_SIGNATURE'] ?? '') as $sig) {
                if (hash_equals($expected, $sig)) {
                    $ok = true;
                    break;
                }
            }
            if (!$ok || abs(time() - (int) $ts) > 300) {
                status_header(403);
                exit;
            }
            $event = json_decode($body, true);
            if (($event['type'] ?? '') === 'payment.paid') {
                $invoice = $event['data']['invoice'] ?? [];
                $order_id = (int) ($invoice['referenceId'] ?? 0);
                $order = $order_id ? wc_get_order($order_id) : null;
                if ($order && !$order->is_paid()) {
                    $order->payment_complete($invoice['id'] ?? '');
                    $order->add_order_note('QRIS lunas via QRIS Listener.');
                }
            }
            status_header(200);
            exit;
        }
    }

    add_filter('woocommerce_payment_gateways', function ($gateways) {
        $gateways[] = 'WC_Gateway_QrisListener';
        return $gateways;
    });
});
