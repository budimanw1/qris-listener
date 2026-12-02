"""Simulator aplikasi Android: pairing + request bertanda tangan HMAC.

Meniru perilaku client hasil bedah: body JSON yang sama dipakai untuk
HMAC dan dikirim; timestamp detik; event id = UUID dari key|postTime.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import urllib.request
import uuid


class ListenerClient:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.device_id: str | None = None
        self.secret: bytes | None = None
        self.config: dict | None = None

    def _request(self, method: str, path: str, body: dict | None,
                 signed: bool = True, admin: bool = False) -> tuple[int, dict]:
        raw = json.dumps(body).encode() if body is not None else b""
        req = urllib.request.Request(self.base + path, data=raw or None, method=method)
        req.add_header("Content-Type", "application/json")
        if admin:
            req.add_header("X-Admin-Token", "dev-admin")
        if signed:
            ts = str(int(time.time()))
            canonical = f"{ts}\n{method}\n{path}\n{raw.decode()}"
            sig = hmac.new(self.secret, canonical.encode(), hashlib.sha256).hexdigest()
            req.add_header("X-KQ-Device", self.device_id)
            req.add_header("X-KQ-Timestamp", ts)
            req.add_header("X-KQ-Signature", sig)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def pair(self, code: str, name: str = "HP Kasir") -> dict:
        status, data = self._request(
            "POST", "/v1/listener/pair",
            {"code": code, "name": name, "appVersion": "0.1.0",
             "deviceHash": hashlib.sha256(b"android-id-simulasi").hexdigest()},
            signed=False,
        )
        assert status == 200, data
        self.device_id = data["deviceId"]
        self.secret = base64.urlsafe_b64decode(data["deviceSecret"] + "==")
        self.config = data["config"]
        return data

    def heartbeat(self) -> tuple[int, dict]:
        return self._request("POST", "/v1/listener/heartbeat",
                             {"appVersion": "0.1.0", "battery": 87, "queue": 0})

    def create_invoice(self, amount: int, description: str = "") -> dict:
        status, data = self._request("POST", "/v1/listener/invoices",
                                     {"amount": amount, "description": description})
        assert status == 201, data
        return data["payment"]

    def send_notification(self, pkg: str, title: str, text: str,
                          post_time: int | None = None) -> dict:
        post_time = post_time or int(time.time() * 1000)
        key = f"0|{pkg}|{post_time}"
        event = {
            "id": str(uuid.UUID(bytes=hashlib.md5(f"{key}|{post_time}".encode()).digest())),
            "pkg": pkg, "title": title, "text": text, "bigText": "", "subText": "",
            "lines": "", "groupSummary": False,
            "postedAt": post_time, "queuedAt": post_time,
        }
        status, data = self._request("POST", "/v1/listener/events", {"events": [event]})
        assert status == 200, data
        return data["results"][0]

    def check(self, amount: int) -> dict:
        status, data = self._request("POST", "/v1/listener/check", {"amount": amount})
        assert status == 200, data
        return data
