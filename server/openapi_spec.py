"""Dokumen OpenAPI 3.1 untuk REST API merchant v2."""
from __future__ import annotations


def _problem_ref(description: str) -> dict:
    return {
        "description": description,
        "content": {
            "application/problem+json": {
                "schema": {"$ref": "#/components/schemas/Problem"}
            }
        },
    }


def spec() -> dict:
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "QRIS Listener Merchant API",
            "version": "2.0.0",
            "description": (
                "API untuk membuat tagihan QRIS dinamis dan menerima "
                "notifikasi pembayaran lunas via webhook. Autentikasi "
                "memakai API key merchant (header `X-API-Key` atau "
                "`Authorization: Bearer <key>`)."
            ),
            "license": {"name": "MIT"},
        },
        "servers": [{"url": "/", "description": "Server ini"}],
        "tags": [{"name": "Invoices", "description": "Tagihan QRIS"},
                 {"name": "Events", "description": "Event akun (webhook & long-poll)"}],
        "paths": {
            "/api/v2/invoices": {
                "post": {
                    "tags": ["Invoices"],
                    "summary": "Buat tagihan QRIS",
                    "description": (
                        "Membuat invoice dengan nominal unik (amount + kode "
                        "unik 1–999) dan QR dinamis. Dukung header "
                        "`Idempotency-Key` agar percobaan ulang tidak "
                        "membuat invoice ganda."
                    ),
                    "operationId": "createInvoice",
                    "parameters": [
                        {"$ref": "#/components/parameters/IdempotencyKey"}
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/InvoiceCreate"}
                            }
                        },
                    },
                    "responses": {
                        "201": {
                            "description": "Invoice dibuat",
                            "headers": {
                                "Location": {
                                    "description": "URL invoice baru",
                                    "schema": {"type": "string"},
                                }
                            },
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Invoice"}
                                }
                            },
                        },
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                        "403": _problem_ref("Scope tidak cukup / permintaan browser ditolak"),
                        "409": _problem_ref("detection_offline / nmid_mismatch"),
                        "422": _problem_ref("Validasi gagal / idempotency key dipakai ulang dengan body berbeda"),
                        "429": _problem_ref("Terlalu banyak request"),
                    },
                },
                "get": {
                    "tags": ["Invoices"],
                    "summary": "Daftar tagihan (cursor pagination)",
                    "operationId": "listInvoices",
                    "parameters": [
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}},
                        {"name": "cursor", "in": "query",
                         "schema": {"type": "string"},
                         "description": "Kursor dari `pagination.next_cursor` halaman sebelumnya"},
                        {"name": "status", "in": "query",
                         "schema": {"type": "string",
                                    "enum": ["pending", "paid", "expired", "cancelled"]}},
                        {"name": "reference_id", "in": "query",
                         "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {
                            "description": "Daftar invoice",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/InvoiceList"}
                                }
                            },
                        },
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                        "429": _problem_ref("Terlalu banyak request"),
                    },
                },
            },
            "/api/v2/invoices/{invoiceId}": {
                "get": {
                    "tags": ["Invoices"],
                    "summary": "Detail tagihan",
                    "operationId": "getInvoice",
                    "parameters": [
                        {"name": "invoiceId", "in": "path", "required": True,
                         "schema": {"type": "string"}},
                        {"name": "If-None-Match", "in": "header",
                         "schema": {"type": "string"},
                         "description": "ETag dari respons sebelumnya; balas 304 bila tidak berubah"},
                    ],
                    "responses": {
                        "200": {
                            "description": "Invoice",
                            "headers": {
                                "ETag": {"description": "Validator cache",
                                         "schema": {"type": "string"}}
                            },
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Invoice"}
                                }
                            },
                        },
                        "304": {"description": "Tidak berubah sejak ETag tersebut"},
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                        "404": _problem_ref("Invoice tidak ditemukan"),
                        "429": _problem_ref("Terlalu banyak request"),
                    },
                }
            },
            "/api/v2/invoices/{invoiceId}/simulate": {
                "post": {
                    "tags": ["Invoices"],
                    "summary": "Simulasikan pembayaran (mode uji)",
                    "operationId": "simulateInvoice",
                    "parameters": [
                        {"name": "invoiceId", "in": "path", "required": True,
                         "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {"description": "Invoice uji ditandai lunas",
                                "content": {"application/json": {
                                    "schema": {"$ref": "#/components/schemas/Invoice"}}}},
                        "403": _problem_ref("Khusus API key mode uji (test_mode_only)"),
                        "404": _problem_ref("Invoice tidak ditemukan"),
                        "409": _problem_ref("Invoice tidak lagi pending"),
                    },
                }
            },
            "/api/v2/events": {
                "get": {
                    "tags": ["Events"],
                    "summary": "Baca event akun (cursor + long-poll)",
                    "description": "Event setelah kursor `after`, terlama dulu, maks 100. Dengan `wait` (maks 30 dtk) request menunggu event baru. Event disimpan 30 hari.",
                    "operationId": "listEvents",
                    "parameters": [
                        {"name": "after", "in": "query", "schema": {"type": "string"}},
                        {"name": "types", "in": "query", "schema": {"type": "string"},
                         "description": "Filter tipe, pisah koma: payment.paid,payment.expired,…"},
                        {"name": "wait", "in": "query",
                         "schema": {"type": "integer", "minimum": 0, "maximum": 30, "default": 0}},
                        {"name": "limit", "in": "query",
                         "schema": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100}},
                    ],
                    "responses": {
                        "200": {"description": "Daftar event + kursor berikutnya",
                                "content": {"application/json": {
                                    "schema": {"$ref": "#/components/schemas/EventList"}}}},
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                        "403": _problem_ref("Scope events:read diperlukan"),
                    },
                }
            },
            "/api/v2/qris": {
                "get": {
                    "tags": ["Invoices"],
                    "summary": "Daftar akun QRIS yang bisa dipakai",
                    "operationId": "listQris",
                    "responses": {
                        "200": {"description": "Daftar QRIS (dengan NMID)",
                                "content": {"application/json": {
                                    "schema": {"type": "object", "properties": {
                                        "data": {"type": "array", "items": {
                                            "$ref": "#/components/schemas/QrisAccount"}}}}}}},
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                    },
                }
            },
            "/api/v2/devices": {
                "get": {
                    "tags": ["Invoices"],
                    "summary": "Daftar HP listener + status online",
                    "operationId": "listDevices",
                    "responses": {
                        "200": {"description": "Daftar perangkat",
                                "content": {"application/json": {
                                    "schema": {"type": "object", "properties": {
                                        "data": {"type": "array", "items": {
                                            "$ref": "#/components/schemas/Device"}}}}}}},
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                    },
                }
            },
            "/api/v2/invoices/{invoiceId}/cancel": {
                "post": {
                    "tags": ["Invoices"],
                    "summary": "Batalkan tagihan pending",
                    "operationId": "cancelInvoice",
                    "parameters": [
                        {"name": "invoiceId", "in": "path", "required": True,
                         "schema": {"type": "string"}}
                    ],
                    "responses": {
                        "200": {
                            "description": "Invoice dibatalkan",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/Invoice"}
                                }
                            },
                        },
                        "401": _problem_ref("API key tidak ada / tidak valid"),
                        "404": _problem_ref("Invoice tidak ditemukan"),
                        "409": _problem_ref("Invoice tidak lagi pending"),
                        "429": _problem_ref("Terlalu banyak request"),
                    },
                }
            },
        },
        "webhooks": {
            "invoicePaid": {
                "post": {
                    "summary": "Invoice lunas",
                    "description": (
                        "Dikirim ke endpoint webhook merchant. Format Standard "
                        "Webhooks: header `webhook-id`, `webhook-timestamp`, "
                        "`webhook-signature` = `v1,` + base64(HMAC-SHA256(key, "
                        "`{id}.{timestamp}.{body}`)), key = base64-decode(secret "
                        "tanpa awalan `whsec_`). Header legacy `X-KQ-*` juga dikirim."
                    ),
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/InvoicePaidEvent"}
                            }
                        }
                    },
                    "responses": {"200": {"description": "Diterima"}},
                }
            }
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "apiKey", "in": "header", "name": "X-API-Key",
                    "description": "API key merchant dari dashboard → Pengaturan",
                },
                "BearerAuth": {
                    "type": "http", "scheme": "bearer",
                    "description": "Alternatif: API key sebagai Bearer token",
                },
            },
            "parameters": {
                "IdempotencyKey": {
                    "name": "Idempotency-Key", "in": "header",
                    "schema": {"type": "string", "maxLength": 255},
                    "description": "Kunci unik per operasi; pengulangan dengan body sama mengembalikan respons awal",
                }
            },
            "schemas": {
                "InvoiceCreate": {
                    "type": "object",
                    "required": ["amount"],
                    "properties": {
                        "amount": {"type": "integer", "minimum": 1,
                                   "maximum": 999999999999999,
                                   "description": "Nominal tagihan (rupiah, tanpa kode unik)"},
                        "description": {"type": "string", "maxLength": 255},
                        "reference_id": {"type": "string", "maxLength": 255,
                                         "description": "ID order dari sistem Anda"},
                        "expires_in_minutes": {"type": "integer", "minimum": 1,
                                               "maximum": 1440, "default": 15},
                        "require_detection": {"type": "boolean", "default": False,
                                              "description": "Tolak (409 detection_offline) bila tidak ada HP listener online 7 menit terakhir"},
                        "expected_nmid": {"type": "string",
                                          "description": "Tolak (409 nmid_mismatch) bila NMID QRIS tidak cocok"},
                        "qris_id": {"type": "string",
                                    "description": "ID akun QRIS; kosongkan untuk akun aktif pertama"},
                    },
                },
                "Invoice": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "amount": {"type": "integer"},
                        "unique_code": {"type": "integer"},
                        "payable": {"type": "integer",
                                    "description": "Nominal persis yang harus dibayar (amount + unique_code)"},
                        "fee": {"type": "integer", "example": 0},
                        "currency": {"type": "string", "example": "IDR"},
                        "description": {"type": "string"},
                        "reference_id": {"type": "string"},
                        "livemode": {"type": "boolean"},
                        "status": {"type": "string",
                                   "enum": ["pending", "paid", "expired", "cancelled"]},
                        "qr_string": {"type": "string",
                                      "description": "Payload QRIS dinamis untuk dirender menjadi QR"},
                        "pay_url": {"type": "string", "format": "uri",
                                    "description": "Halaman bayar hosted untuk pembeli"},
                        "qris_label": {"type": "string"},
                        "created_at": {"type": "string", "format": "date-time"},
                        "expires_at": {"type": "string", "format": "date-time"},
                        "paid_at": {"type": ["string", "null"], "format": "date-time"},
                    },
                },
                "InvoiceList": {
                    "type": "object",
                    "properties": {
                        "data": {"type": "array",
                                 "items": {"$ref": "#/components/schemas/Invoice"}},
                        "pagination": {
                            "type": "object",
                            "properties": {
                                "next_cursor": {"type": ["string", "null"]},
                                "has_more": {"type": "boolean"},
                            },
                        },
                    },
                },
                "InvoicePaidEvent": {
                    "type": "object",
                    "description": "Envelope event (webhook & Events API)",
                    "properties": {
                        "id": {"type": "string", "example": "evt_…"},
                        "type": {"type": "string",
                                 "enum": ["payment.paid", "payment.expired",
                                          "payment.cancelled", "payment.unmatched",
                                          "device.online", "device.offline"]},
                        "livemode": {"type": "boolean"},
                        "created_at": {"type": "string", "format": "date-time"},
                        "data": {"type": "object",
                                 "description": "Isi event; untuk payment.* berisi {invoice: …}"},
                    },
                },
                "EventList": {
                    "type": "object",
                    "properties": {
                        "events": {"type": "array",
                                   "items": {"$ref": "#/components/schemas/InvoicePaidEvent"}},
                        "next": {"type": ["string", "null"],
                                 "description": "Kirim sebagai `after` pada panggilan berikutnya"},
                    },
                },
                "QrisAccount": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"}, "label": {"type": "string"},
                        "provider": {"type": "string"}, "nmid": {"type": "string"},
                        "usable": {"type": "boolean"},
                    },
                },
                "Device": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"}, "name": {"type": "string"},
                        "app_version": {"type": "string"},
                        "online": {"type": "boolean"},
                        "last_seen_at": {"type": ["string", "null"], "format": "date-time"},
                    },
                },
                "Problem": {
                    "type": "object",
                    "description": "RFC 9457 Problem Details",
                    "properties": {
                        "type": {"type": "string", "format": "uri"},
                        "title": {"type": "string"},
                        "status": {"type": "integer"},
                        "detail": {"type": "string"},
                        "instance": {"type": "string"},
                        "code": {"type": "string",
                                 "description": "Kode error stabil untuk program"},
                        "errors": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "field": {"type": "string"},
                                    "message": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        },
        "security": [{"ApiKeyAuth": []}, {"BearerAuth": []}],
    }
