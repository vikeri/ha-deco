"""A fake TP-Link Deco that speaks the encrypted LuCI protocol used by api.py.

It is strict on purpose: every request is checked the way a real Deco would
(RSA-signed AES key, md5(username+password) hash, seq + data length, sysauth
cookie and stok), so the integration's real auth/crypto path is exercised.

Control endpoints (plain JSON, no auth) let the e2e driver move clients:
  GET  /_control/state
  POST /_control/clients   {"<mac>": {"online": true|false, "deco": "<deco mac>"}}
"""

import argparse
import base64
import hashlib
import json
import logging
import secrets
from urllib.parse import parse_qs

from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA
from aiohttp import web
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher
from cryptography.hazmat.primitives.ciphers import algorithms
from cryptography.hazmat.primitives.ciphers import modes

_LOGGER = logging.getLogger("fake_deco")

MASTER = "AA-00-00-00-00-01"
SATELLITE = "AA-00-00-00-00-02"


def _b64(name: str) -> str:
    return base64.b64encode(name.encode()).decode()


def _rsa_decrypt_blocks(key: RSA.RsaKey, hex_text: str) -> bytes:
    block_hex = key.size_in_bytes() * 2
    cipher = PKCS1_v1_5.new(key)
    out = b""
    for i in range(0, len(hex_text), block_hex):
        chunk = cipher.decrypt(bytes.fromhex(hex_text[i : i + block_hex]), None)
        if chunk is None:
            raise ValueError("RSA block failed to decrypt")
        out += chunk
    return out


def _aes(key: bytes, iv: bytes):
    return Cipher(algorithms.AES(key), modes.CBC(iv))


def _aes_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> str:
    padder = padding.PKCS7(128).padder()
    enc = _aes(key, iv).encryptor()
    data = padder.update(plaintext) + padder.finalize()
    return base64.b64encode(enc.update(data) + enc.finalize()).decode()


def _aes_decrypt(key: bytes, iv: bytes, b64: str) -> bytes:
    dec = _aes(key, iv).decryptor()
    raw = dec.update(base64.b64decode(b64)) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    return unpadder.update(raw) + unpadder.finalize()


class FakeDeco:
    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password
        self.password_key = RSA.generate(1024)
        self.sign_key = RSA.generate(1024)
        self.seq = secrets.randbelow(10**9)
        self.sessions: dict[str, dict] = {}  # sysauth cookie -> stok, AES key/IV
        self.forbidden: list[str] = []
        self.attempts_allowed = 10
        self.request_log: list[str] = []
        self.decos = [
            {"mac": MASTER, "role": "master", "custom_nickname": _b64("Living Room")},
            {"mac": SATELLITE, "role": "slave", "nickname": "bed_room"},
        ]
        self.clients = {
            "11-22-33-44-55-01": {
                "name": "Alice's iPhone",
                "ip": "192.168.68.101",
                "online": True,
                "deco": MASTER,
                "connection_type": "band5",
                "interface": "main",
            },
            "11-22-33-44-55-02": {
                "name": "Bob's Pixel",
                "ip": "192.168.68.102",
                "online": True,
                "deco": SATELLITE,
                "connection_type": "band2_4",
                "interface": "main",
            },
            "11-22-33-44-55-03": {
                "name": "Office Laptop",
                "ip": "192.168.68.103",
                "online": True,
                "deco": MASTER,
                "connection_type": "wired",
                "interface": "main",
            },
        }

    # -- helpers -------------------------------------------------------------
    def _verify_signed(
        self, body: str, *, is_login: bool, session: dict | None = None
    ) -> tuple[bytes, bytes, dict]:
        """Check a sign/data request the way the Deco web UI's tpEncrypt.js builds it.

        Login: sign = RSA("k=<key>&i=<iv>&h=<md5(admin+pw)>&s=<seq+len(data)>").
        After login: sign = RSA("h=...&s=..."); the AES key/IV are the ones
        bound to the session at login. Like a Deco X60, a post-login sign that
        repeats k/i is answered with 403.
        """
        form = parse_qs(body, strict_parsing=True)
        sign_hex = form["sign"][0]
        data = form["data"][0]
        sign = dict(
            part.split("=", 1)
            for part in _rsa_decrypt_blocks(self.sign_key, sign_hex).decode().split("&")
        )
        if int(sign["s"]) != self.seq + len(data):
            raise ValueError(f"bad seq: {sign['s']} != {self.seq}+{len(data)}")
        if is_login:
            # Login is judged on the RSA-encrypted password (-5002), not on h.
            key, iv = sign["k"].encode(), sign["i"].encode()
        else:
            if "k" in sign or "i" in sign:
                raise PermissionError("AES key/IV repeated in a post-login sign")
            expected_hash = hashlib.md5(
                f"{self.username}{self.password}".encode()
            ).hexdigest()
            if sign["h"] != expected_hash:
                raise PermissionError("bad credential hash in sign")
            key, iv = session["key"], session["iv"]
        payload = json.loads(_aes_decrypt(key, iv, data))
        return key, iv, payload

    def _encrypted(self, key: bytes, iv: bytes, obj: dict) -> web.Response:
        return web.json_response({"data": _aes_encrypt(key, iv, json.dumps(obj).encode())})

    # -- handlers ------------------------------------------------------------
    async def luci(self, request: web.Request) -> web.Response:
        tail = request.match_info["tail"]  # ";stok=<x>/<path>"
        if not tail.startswith(";stok="):
            raise web.HTTPNotFound()
        stok, _, path = tail[len(";stok=") :].partition("/")
        form = request.query.get("form")
        body = await request.text()
        self.request_log.append(f"{path}?form={form}")

        if path == "login" and form in ("keys", "auth"):
            if form == "keys":
                k = self.password_key
                result = {"password": [f"{k.n:x}", f"{k.e:x}"]}
            else:
                k = self.sign_key
                result = {"key": [f"{k.n:x}", f"{k.e:x}"], "seq": self.seq}
            return web.json_response({"error_code": 0, "result": result})

        is_login = path == "login" and form == "login"
        session = None
        if not is_login:
            # CSRF check like Deco X60 firmware: login is exempt, everything
            # authenticated needs a same-origin Origin or Referer.
            own_origin = f"{request.scheme}://{request.host}"
            origin = request.headers.get("Origin", "")
            referer = request.headers.get("Referer", "")
            if origin != own_origin and not referer.startswith(own_origin + "/"):
                self.forbidden.append(f"{path}?form={form}: no same-origin Origin/Referer")
                raise web.HTTPForbidden()
            session = self.sessions.get(request.cookies.get("sysauth"))
            if session is None or session["stok"] != stok:
                return web.json_response({"error_code": -5002})

        try:
            key, iv, payload = self._verify_signed(
                body, is_login=is_login, session=session
            )
        except PermissionError as err:
            _LOGGER.warning("403 for %s: %s", path, err)
            self.forbidden.append(f"{path}?form={form}: {err}")
            raise web.HTTPForbidden()
        except Exception as err:  # malformed request = client bug
            _LOGGER.error("Rejected request to %s: %s", path, err)
            raise web.HTTPBadRequest(text=str(err))

        if is_login:
            password = _rsa_decrypt_blocks(
                self.password_key, payload["params"]["password"]
            ).decode()
            if password != self.password:
                self.attempts_allowed -= 1
                return self._encrypted(
                    key,
                    iv,
                    {
                        "error_code": -5002,
                        "result": {"attemptsAllowed": self.attempts_allowed},
                    },
                )
            new_stok = secrets.token_hex(16)
            cookie = secrets.token_hex(16)
            self.sessions[cookie] = {"stok": new_stok, "key": key, "iv": iv}
            resp = self._encrypted(
                key, iv, {"error_code": 0, "result": {"stok": new_stok}}
            )
            resp.headers["Set-Cookie"] = f"sysauth={cookie}; path=/cgi-bin/luci"
            return resp

        if path == "admin/device" and form == "device_list":
            return self._encrypted(
                key, iv, {"error_code": 0, "result": {"device_list": self.decos}}
            )
        if path == "admin/client" and form == "client_list":
            deco_mac = payload["params"]["device_mac"]
            clients = [
                {
                    "mac": mac,
                    "name": _b64(c["name"]),
                    "ip": c["ip"],
                    "online": True,
                    "connection_type": c["connection_type"],
                    "interface": c["interface"],
                    "down_speed": 0,
                    "up_speed": 0,
                }
                for mac, c in self.clients.items()
                if c["online"] and deco_mac in ("default", c["deco"])
            ]
            return self._encrypted(
                key, iv, {"error_code": 0, "result": {"client_list": clients}}
            )
        if path == "admin/system" and form == "logout":
            self.sessions.pop(request.cookies.get("sysauth"), None)
            return self._encrypted(key, iv, {"error_code": 0})

        _LOGGER.error("Unhandled endpoint %s form=%s", path, form)
        raise web.HTTPNotFound()

    async def control_state(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "clients": self.clients,
                "sessions": len(self.sessions),
                "forbidden": self.forbidden,
                "requests": self.request_log,
            }
        )

    async def control_clients(self, request: web.Request) -> web.Response:
        for mac, changes in (await request.json()).items():
            self.clients.setdefault(
                mac,
                {
                    "name": mac,
                    "ip": "192.168.68.200",
                    "online": True,
                    "deco": MASTER,
                    "connection_type": "band5",
                    "interface": "main",
                },
            ).update(changes)
        return web.json_response(self.clients)


def make_app(username: str, password: str) -> web.Application:
    deco = FakeDeco(username, password)
    app = web.Application()
    app.router.add_post("/cgi-bin/luci/{tail:.*}", deco.luci)
    app.router.add_get("/_control/state", deco.control_state)
    app.router.add_post("/_control/clients", deco.control_clients)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", default="correct-horse")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    web.run_app(make_app(args.username, args.password), host="127.0.0.1", port=args.port)
