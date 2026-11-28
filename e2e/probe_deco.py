"""Probe a real Deco with the integration's API code, in several request variants.

Run it yourself (the password is read from the environment, never printed):

    export DECO_PASSWORD='...'          # Deco owner password
    /tmp/deco-venv/bin/python e2e/probe_deco.py [https://192.168.68.1]

Variants:
  A  k/i in every signature, no browser headers   (behaviour of 9c1f568)
  B  k/i only in the login signature, no headers  (ec9cf76)
  C  k/i in every signature, browser headers
  D  k/i only in the login signature, headers     (current code)
  E  A with Home Assistant's User-Agent
  F  D with Home Assistant's User-Agent

Each variant logs in, lists Decos and clients, then logs out. Output is
status codes and counts only. Running it logs other owner sessions out.
"""

import asyncio
import logging
import os
import re
from pathlib import Path
import sys

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from custom_components.deco_presence import api as deco_api  # noqa: E402

BROWSER_ONLY_HEADERS = {"origin", "referer", "x-requested-with", "accept"}

# The API logs request URLs, which contain the session token (stok).
logging.getLogger("custom_components").setLevel(logging.CRITICAL + 1)


def make_api(session, host, password, *, ki_always: bool, headers: bool):
    api = deco_api.TplinkDecoApi(session, host, "admin", password, False, 0, 15)

    if ki_always:
        original_sign = api._encode_sign
        api._encode_sign = lambda data_len, is_login=False: original_sign(data_len, True)

    if not headers:
        original_post = session.post

        def post(url, *args, headers=None, **kwargs):
            headers = {k: v for k, v in (headers or {}).items() if k.lower() not in BROWSER_ONLY_HEADERS}
            return original_post(url, *args, headers=headers, **kwargs)

        api._session = type("S", (), {"post": staticmethod(post)})()
    return api


SHOWN: list = []
WATCH_IPS = {"192.168.68.50", "192.168.68.59"} | set(filter(None, os.environ.get("DECO_WATCH_IPS", "").split(",")))
HA_USER_AGENT = "HomeAssistant/2026.11.0 aiohttp/3.13.2 Python/3.13"


async def run_variant(name, host, password, user_agent=None, **flags):
    session_headers = {"User-Agent": user_agent} if user_agent else None
    async with aiohttp.ClientSession(headers=session_headers) as session:
        api = make_api(session, host, password, **flags)
        try:
            devices = await api.async_list_devices()
            clients = await api.async_list_clients()
            online = sum(1 for c in clients if c.get("online"))
            result = f"OK  decos={len(devices)} clients={len(clients)} online={online}"
            if not SHOWN:
                SHOWN.append(True)
                for c in clients:
                    if c.get("ip") in WATCH_IPS:
                        fields = {k: v for k, v in c.items() if k not in ("mac", "name", "down_speed", "up_speed")}
                        print(f"   client {c.get('ip')}: {fields}")
        except Exception as err:  # report the type and status only
            text = re.sub(r"stok=[^/?&'\"\s]*", "stok=<redacted>", str(err))
            result = f"FAIL {type(err).__name__}: {text[:200]}"
        finally:
            await api.async_logout()
    print(f"{name}: {result}")


async def main():
    password = os.environ.get("DECO_PASSWORD")
    if not password:
        sys.exit("Set DECO_PASSWORD first (export DECO_PASSWORD='...').")
    host = sys.argv[1] if len(sys.argv) > 1 else "https://192.168.68.1"
    for name, flags in (
        ("A ki-always, no-headers", {"ki_always": True, "headers": False}),
        ("B ki-login,  no-headers", {"ki_always": False, "headers": False}),
        ("C ki-always, headers   ", {"ki_always": True, "headers": True}),
        ("D ki-login,  headers   ", {"ki_always": False, "headers": True}),
        ("E like A + HA user-agent", {"ki_always": True, "headers": False, "user_agent": HA_USER_AGENT}),
        ("F like D + HA user-agent", {"ki_always": False, "headers": True, "user_agent": HA_USER_AGENT}),
    ):
        await run_variant(name, host, password, **flags)
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
