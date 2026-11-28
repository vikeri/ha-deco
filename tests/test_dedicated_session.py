"""The integration owns its HTTP session and logs 403s without secrets."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import aiohttp
from multidict import CIMultiDict
import pytest
from yarl import URL

from custom_components.deco_presence import async_create_and_refresh_coordinators
from custom_components.deco_presence.api import TplinkDecoApi


@pytest.mark.asyncio
async def test_session_has_no_shared_cookie_jar_and_closes_when_setup_fails():
    session = MagicMock(close=AsyncMock())
    deco_coordinator = MagicMock()
    deco_coordinator._async_update_data = AsyncMock(side_effect=RuntimeError("403"))
    with (
        patch(
            "custom_components.deco_presence.aiohttp.ClientSession", return_value=session
        ) as session_class,
        patch("custom_components.deco_presence.TplinkDecoApi"),
        patch(
            "custom_components.deco_presence.TplinkDecoUpdateCoordinator",
            return_value=deco_coordinator,
        ),
        pytest.raises(RuntimeError),
    ):
        await async_create_and_refresh_coordinators(MagicMock(), {"host": "http://deco"})

    jar = session_class.call_args.kwargs["cookie_jar"]
    assert isinstance(jar, aiohttp.DummyCookieJar)
    session.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_close_session_closes_the_owned_session():
    session = MagicMock(close=AsyncMock())
    api = TplinkDecoApi(session, "http://deco", "admin", "pw", True)
    await api.async_close_session()
    session.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_forbidden_log_names_cookies_but_never_values_or_stok(caplog):
    api = TplinkDecoApi(MagicMock(), "https://deco", "admin", "pw", False)
    api._stok = "s3cr3tstok"
    response = SimpleNamespace(
        request_info=SimpleNamespace(
            headers=CIMultiDict(
                {"Cookie": "sysauth=deadbeef; other=1", "Origin": "https://deco"}
            ),
            url=URL("https://deco/cgi-bin/luci/;stok=s3cr3tstok/admin/device"),
        ),
        headers=CIMultiDict({"Content-Type": "text/html", "Set-Cookie": "x=y"}),
        text=AsyncMock(return_value="<html>denied stok=s3cr3tstok</html>"),
    )
    with caplog.at_level(logging.WARNING):
        await api._log_forbidden("List Devices", response)

    message = caplog.records[-1].getMessage()
    assert "cookies=['other', 'sysauth']" in message
    assert "stok_in_url=True" in message
    assert "deadbeef" not in message and "s3cr3tstok" not in message
    assert "Set-Cookie" not in message
    assert "denied stok=<redacted>" in message
