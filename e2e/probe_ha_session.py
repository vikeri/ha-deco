"""Run the integration's API through a session built like Home Assistant's shared one.

Meant to run inside the Home Assistant container (needs homeassistant importable):
    DECO_PASSWORD=... PYTHONPATH=/config python3 probe_ha_session.py https://192.168.68.1
"""

import asyncio
import logging
import os
import re
import sys
from types import MappingProxyType

import aiohttp
from homeassistant.helpers import aiohttp_client as hac
from homeassistant.util import ssl as ssl_util
from homeassistant.helpers.json import json_dumps
from multidict import CIMultiDict

from custom_components.deco_presence import api as deco_api

logging.getLogger("custom_components").setLevel(logging.CRITICAL + 1)


def ha_like_session(verify_ssl: bool = True) -> aiohttp.ClientSession:
    ctx = (ssl_util.client_context if verify_ssl else ssl_util.client_context_no_verify)(
        ssl_util.SSLCipherList.PYTHON_DEFAULT, ssl_util.SSL_ALPN_HTTP11
    )
    connector = hac.HomeAssistantTCPConnector(
        ssl=ctx, limit=hac.MAXIMUM_CONNECTIONS, limit_per_host=hac.MAXIMUM_CONNECTIONS_PER_HOST
    )
    session = aiohttp.ClientSession(
        connector=connector,
        json_serialize=json_dumps,
        response_class=hac.HassClientResponse,
        middlewares=(hac._ssrf_redirect_middleware,),
        max_line_size=hac.MAXIMUM_HEADER_SIZE,
        max_field_size=hac.MAXIMUM_HEADER_SIZE,
    )
    headers = CIMultiDict(session.headers)
    headers["User-Agent"] = hac.SERVER_SOFTWARE
    session._default_headers = MappingProxyType(headers)
    return session


async def attempt(label, host, password, session):
    api = deco_api.TplinkDecoApi(session, host, "admin", password, False, 0, 15)
    try:
        devices = await api.async_list_devices()
        clients = await api.async_list_clients()
        result = f"OK  decos={len(devices)} clients={len(clients)}"
    except Exception as err:
        text = re.sub(r"stok=[^/?&'\"\s]*", "stok=<redacted>", str(err))
        result = f"FAIL {type(err).__name__}: {text[:160]}"
    finally:
        await api.async_logout()
    print(f"{label}: {result}")


async def main():
    password = os.environ["DECO_PASSWORD"]
    host = sys.argv[1] if len(sys.argv) > 1 else "https://192.168.68.1"
    for verify in (True, False):
        session = ha_like_session(verify)
        await attempt(f"HA-like session (connector verify_ssl={verify})", host, password, session)
        await attempt(f"HA-like session, 2nd login on same session (verify_ssl={verify})", host, password, session)
        await session.close()
        await asyncio.sleep(1)


asyncio.run(main())
