"""Probe a real Deco with the integration's API code, in several request variants.

Run it yourself (the password is read from the environment, never printed):

    export DECO_PASSWORD='...'          # Deco owner password
    /tmp/deco-venv/bin/python e2e/probe_deco.py [https://192.168.68.1]

Variants:
  A  k/i in every signature, no browser headers   (behaviour of 9c1f568)
  B  k/i only in the login signature, no headers  (ec9cf76)
  C  k/i in every signature, browser headers
  D  k/i only in the login signature, headers     (current code)

Each variant logs in, lists Decos and clients, then logs out. Output is
status codes and counts only. Running it logs other owner sessions out.
"""

import asyncio
import logging
import os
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


async def run_variant(name, host, password, **flags):
    async with aiohttp.ClientSession() as session:
        api = make_api(session, host, password, **flags)
        try:
            devices = await api.async_list_devices()
            clients = await api.async_list_clients()
            online = sum(1 for c in clients if c.get("online"))
            result = f"OK  decos={len(devices)} clients={len(clients)} online={online}"
        except Exception as err:  # report the type and status only
            text = str(err)
            status = "403" if "403" in text else ""
            result = f"FAIL {type(err).__name__} {status}".rstrip()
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
    ):
        await run_variant(name, host, password, **flags)
        await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main())
