"""End-to-end test: real Home Assistant + deco_presence + a strict fake Deco.

Usage (from the repo root, in a venv with homeassistant installed):
    python e2e/run_e2e.py [--keep]

Starts the fake Deco and `hass` in a throwaway config dir, onboards a user,
then drives everything through Home Assistant's own REST/WebSocket APIs:
config flow (bad + good password), entity creation, home -> not_home after
consider_home, new client discovery, restore after restart, options flow,
and entry removal (logout). Exits non-zero if any check fails.
"""

import argparse
import asyncio
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import aiohttp

REPO = Path(__file__).resolve().parent.parent
HA_PORT = 18123
DECO_PORT = 18080
HA = f"http://127.0.0.1:{HA_PORT}"
DECO = f"http://127.0.0.1:{DECO_PORT}"
USERNAME, PASSWORD = "admin", "correct-horse"
# consider_home > 2 * scan_interval, so a check one poll after leaving must still be "home".
SCAN_INTERVAL, CONSIDER_HOME = 10, 30
CLIENT_ID = f"{HA}/"

ALICE = "device_tracker.alice_s_iphone"
BOB = "device_tracker.bob_s_pixel"
LAPTOP = "device_tracker.office_laptop"
CAROL = "device_tracker.carol_s_watch"

ALLOWED_DECO_REQUESTS = {
    "login?form=keys",
    "login?form=auth",
    "login?form=login",
    "admin/device?form=device_list",
    "admin/client?form=client_list",
    "admin/system?form=logout",
}

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)
    return ok


async def wait_for(predicate, timeout: float, interval: float = 1.0):
    deadline = time.monotonic() + timeout
    while True:
        result = await predicate()
        if result or time.monotonic() > deadline:
            return result
        await asyncio.sleep(interval)


class Hass:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.proc: subprocess.Popen | None = None
        self.session = aiohttp.ClientSession()
        self.token: str | None = None

    def start(self) -> None:
        log = open(self.config_dir / "hass.stdout.log", "a")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "homeassistant", "-c", str(self.config_dir), "--skip-pip"],
            stdout=log,
            stderr=subprocess.STDOUT,
        )

    async def wait_ready(self) -> None:
        async def up():
            try:
                async with self.session.get(f"{HA}/manifest.json") as r:
                    return r.status == 200
            except aiohttp.ClientError:
                return False

        assert await wait_for(up, 120), "Home Assistant did not start"

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(60)

    @property
    def headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    async def onboard(self) -> None:
        async with self.session.post(
            f"{HA}/api/onboarding/users",
            json={"client_id": CLIENT_ID, "name": "e2e", "username": "e2e", "password": "e2e-pass", "language": "en"},
        ) as r:
            code = (await r.json())["auth_code"]
        async with self.session.post(
            f"{HA}/auth/token",
            data={"grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID},
        ) as r:
            self.token = (await r.json())["access_token"]
        for step in ("core_config", "analytics", "integration"):
            data = {"client_id": CLIENT_ID, "redirect_uri": CLIENT_ID} if step == "integration" else {}
            async with self.session.post(f"{HA}/api/onboarding/{step}", json=data, headers=self.headers):
                pass

    async def login(self) -> None:
        async with self.session.post(
            f"{HA}/auth/login_flow",
            json={"client_id": CLIENT_ID, "handler": ["homeassistant", None], "redirect_uri": CLIENT_ID},
        ) as r:
            flow_id = (await r.json())["flow_id"]
        async with self.session.post(
            f"{HA}/auth/login_flow/{flow_id}",
            json={"client_id": CLIENT_ID, "username": "e2e", "password": "e2e-pass"},
        ) as r:
            code = (await r.json())["result"]
        async with self.session.post(
            f"{HA}/auth/token",
            data={"grant_type": "authorization_code", "code": code, "client_id": CLIENT_ID},
        ) as r:
            self.token = (await r.json())["access_token"]

    async def req(self, method: str, path: str, json=None):
        async with self.session.request(method, f"{HA}{path}", json=json, headers=self.headers) as r:
            body = await r.json() if r.content_type == "application/json" else await r.text()
            return r.status, body

    async def state(self, entity_id: str):
        status, body = await self.req("GET", f"/api/states/{entity_id}")
        return body if status == 200 else None

    async def ws(self, msg: dict):
        async with self.session.ws_connect(f"{HA}/api/websocket") as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": self.token})
            assert (await ws.receive_json())["type"] == "auth_ok"
            await ws.send_json({"id": 1, **msg})
            return (await ws.receive_json())["result"]

    async def entity_registry(self):
        return {
            e["entity_id"]: e
            for e in await self.ws({"type": "config/entity_registry/list"})
            if e["platform"] == "deco_presence"
        }


async def deco(session: aiohttp.ClientSession, method: str, path: str, json=None):
    async with session.request(method, f"{DECO}{path}", json=json) as r:
        return await r.json()


def flow_data(**overrides):
    data = {
        "host": DECO,
        "password": PASSWORD,
        "interval_seconds": str(SCAN_INTERVAL),
        "device_list_interval": SCAN_INTERVAL,
        "consider_home": CONSIDER_HOME,
        "timeout_error_retries": 1,
        "timeout_seconds": 10,
        "verify_ssl": True,
        "link_client_devices": True,
        "enable_new_client_trackers": True,
    }
    data.update(overrides)
    return data


async def main(keep: bool) -> int:
    config_dir = Path(tempfile.mkdtemp(prefix="deco-presence-e2e-"))
    (config_dir / "custom_components").mkdir()
    os.symlink(REPO / "custom_components" / "deco_presence", config_dir / "custom_components" / "deco_presence")
    (config_dir / "configuration.yaml").write_text(
        f"""
homeassistant:
  name: e2e
  time_zone: UTC
  country: SE
http:
  server_host: 127.0.0.1
  server_port: {HA_PORT}
frontend:
config:
api:
onboarding:
logger:
  default: warning
  logs:
    custom_components.deco_presence: debug
"""
    )
    print(f"config dir: {config_dir}")

    deco_log = open(config_dir / "fake_deco.log", "w")
    deco_proc = subprocess.Popen(
        [sys.executable, str(REPO / "e2e" / "fake_deco.py"), "--port", str(DECO_PORT),
         "--username", USERNAME, "--password", PASSWORD],
        stdout=deco_log, stderr=subprocess.STDOUT,
    )
    hass = Hass(config_dir)
    s = hass.session
    try:
        await asyncio.sleep(1.5)
        hass.start()
        await hass.wait_ready()
        await hass.onboard()

        print("\n1. Config flow")
        status, flow = await hass.req("POST", "/api/config/config_entries/flow", {"handler": "deco_presence"})
        check("integration is discoverable and shows the user form", status == 200 and flow.get("step_id") == "user", str(flow))
        fields = {f["name"] for f in flow.get("data_schema", [])}
        check("form has no leftover non-tracking options",
              not fields & {"syslog_enabled", "experimental_wifi_optimization", "deco_prefix", "expose_wifi_ssids"}, str(fields))
        check("form has no username field (browser autofill can't break signing)",
              "username" not in fields, str(fields))
        _, res = await hass.req("POST", f"/api/config/config_entries/flow/{flow['flow_id']}", flow_data(password="wrong"))
        check("wrong password is rejected with invalid_auth", res.get("errors") == {"base": "invalid_auth"}, str(res))
        _, res = await hass.req("POST", f"/api/config/config_entries/flow/{flow['flow_id']}", flow_data())
        check("correct password creates the entry", res.get("type") == "create_entry", str(res))
        entry_id = res["result"]["entry_id"]

        print("\n2. Trackers for connected clients")

        async def all_home():
            states = [await hass.state(e) for e in (ALICE, BOB, LAPTOP)]
            return states if all(st and st["state"] == "home" for st in states) else None

        states = await wait_for(all_home, 45)
        check("Alice, Bob and the laptop are all 'home'", bool(states))
        alice = await hass.state(ALICE)
        attrs = alice["attributes"] if alice else {}
        check("tracker attributes are populated",
              attrs.get("ip") == "192.168.68.101" and attrs.get("deco_device") == "Living Room"
              and attrs.get("source_type") == "router", str(attrs))
        bob = await hass.state(BOB)
        check("satellite node name is resolved for clients on it",
              bob and bob["attributes"].get("deco_device") == "Bed Room", str(bob))
        _, all_states = await hass.req("GET", "/api/states")
        ours = sorted(st["entity_id"] for st in all_states if st["entity_id"].split(".")[0] != "device_tracker"
                      and "deco" in st["entity_id"])
        reg = await hass.entity_registry()
        check("only device_tracker entities are created",
              all(e.startswith("device_tracker.") for e in reg) and not ours, f"{sorted(reg)} {ours}")
        check("no tracker for the Deco nodes themselves", len(reg) == 3, str(sorted(reg)))

        print("\n3. Leaving and coming home")
        t_left = time.time()
        await deco(s, "POST", "/_control/clients", {"11-22-33-44-55-02": {"online": False}})
        # Guarantees at least one poll has seen Bob missing, still inside the window.
        await asyncio.sleep(SCAN_INTERVAL + 2)
        bob = await hass.state(BOB)
        check("Bob is still 'home' inside the consider_home window", bob["state"] == "home", bob["state"])

        async def bob_away():
            st = await hass.state(BOB)
            return st if st["state"] == "not_home" else None

        bob = await wait_for(bob_away, CONSIDER_HOME + 2 * SCAN_INTERVAL + 10)
        check("Bob becomes 'not_home' after consider_home", bool(bob))
        if bob:
            from datetime import datetime
            away_after = datetime.fromisoformat(bob["last_changed"]).timestamp() - t_left
            check(f"transition happened after >= consider_home - scan_interval ({away_after:.0f}s)",
                  away_after >= CONSIDER_HOME - SCAN_INTERVAL, f"{away_after:.1f}s")
        alice = await hass.state(ALICE)
        check("Alice is unaffected", alice["state"] == "home")
        await deco(s, "POST", "/_control/clients", {"11-22-33-44-55-02": {"online": True}})

        async def bob_home():
            st = await hass.state(BOB)
            return st if st["state"] == "home" else None

        check("Bob flips back to 'home' on the next poll", bool(await wait_for(bob_home, 2 * SCAN_INTERVAL + 5)))

        print("\n4. New client discovery")
        await deco(s, "POST", "/_control/clients",
                   {"11-22-33-44-55-04": {"name": "Carol's Watch", "deco": "AA-00-00-00-00-02"}})

        async def carol():
            st = await hass.state(CAROL)
            return st if st and st["state"] == "home" else None

        check("a client that joins later gets a tracker that is 'home'", bool(await wait_for(carol, 2 * SCAN_INTERVAL + 5)))

        print("\n5. Restart while a client is away (restore seeding)")
        await deco(s, "POST", "/_control/clients", {"11-22-33-44-55-03": {"online": False}})
        hass.stop()
        hass.start()
        await hass.wait_ready()
        await hass.login()

        async def restored():
            st = await hass.state(LAPTOP)
            a = await hass.state(ALICE)
            return (st, a) if st and a and a["state"] == "home" else None

        res = await wait_for(restored, 60)
        laptop = res[0] if res else None
        check("absent laptop still has a tracker after restart", laptop is not None)
        check("absent laptop is 'not_home' after restart", laptop is not None and laptop["state"] == "not_home",
              laptop and laptop["state"])
        check("its last known IP is restored", laptop is not None and laptop["attributes"].get("ip") == "192.168.68.103",
              laptop and str(laptop["attributes"]))

        print("\n6. Options flow")
        _, oflow = await hass.req("POST", "/api/config/config_entries/options/flow", {"handler": entry_id})
        ofields = {f["name"] for f in oflow.get("data_schema", [])}
        check("options form opens with tracking-only fields", oflow.get("step_id") == "init"
              and "consider_home" in ofields and "syslog_enabled" not in ofields, str(ofields))
        _, ores = await hass.req("POST", f"/api/config/config_entries/options/flow/{oflow['flow_id']}",
                                 {"consider_home": 120, "client_prefix": "Deco"})
        check("options are saved", ores.get("type") == "create_entry", str(ores))

        async def reloaded():
            st = await hass.state(ALICE)
            return st if st and st["attributes"].get("friendly_name", "").startswith("Deco ") else None

        alice = await wait_for(reloaded, 30)
        check("entry reloads with the new options (name prefix applied)", bool(alice),
              str(await hass.state(ALICE)))
        _, entries = await hass.req("GET", "/api/config/config_entries/entry?domain=deco_presence")
        check("entry is loaded", entries and entries[0]["state"] == "loaded", str(entries))

        print("\n7. Removal")
        before = (await deco(s, "GET", "/_control/state"))["sessions"]
        status, _ = await hass.req("DELETE", f"/api/config/config_entries/entry/{entry_id}")
        await asyncio.sleep(2)
        after = (await deco(s, "GET", "/_control/state"))["sessions"]
        check("removing the entry logs out of the Deco", status == 200 and after == before - 1, f"{before}->{after}")
        check("trackers are gone", not await hass.entity_registry())

        print("\n8. Default settings: trackers for never-seen MACs start disabled")
        # HA only auto-disables a ScannerEntity whose MAC matches no known device,
        # so use a client HA has never seen (the others have devices from step 2).
        await deco(s, "POST", "/_control/clients",
                   {"11-22-33-44-55-05": {"name": "Dave's Tablet"}})
        _, flow = await hass.req("POST", "/api/config/config_entries/flow", {"handler": "deco_presence"})
        _, res = await hass.req("POST", f"/api/config/config_entries/flow/{flow['flow_id']}",
                                flow_data(enable_new_client_trackers=False))
        check("second entry with defaults is created", res.get("type") == "create_entry", str(res))
        dave_id = "device_tracker.dave_s_tablet"

        async def dave_registered():
            return (await hass.entity_registry()).get(dave_id)

        dave = await wait_for(dave_registered, 2 * SCAN_INTERVAL + 10)
        check("unknown client's tracker is registered but disabled",
              dave is not None and dave["disabled_by"] == "integration", str(dave))
        check("disabled tracker has no state", await hass.state(dave_id) is None)
        alice = (await hass.entity_registry()).get(ALICE)
        check("tracker for an already-known MAC is enabled (HA's rule)",
              alice is not None and alice["disabled_by"] is None, str(alice))
        await hass.req("DELETE", f"/api/config/config_entries/entry/{res['result']['entry_id']}")

        print("\n9. Audit")
        state = await deco(s, "GET", "/_control/state")
        check("Deco never answered 403 (signature matches the web UI)", not state["forbidden"],
              "; ".join(state["forbidden"][:3]))
        requests = set(state["requests"])
        check("integration only called login/device_list/client_list/logout", requests <= ALLOWED_DECO_REQUESTS,
              str(requests - ALLOWED_DECO_REQUESTS))
        log = (config_dir / "home-assistant.log").read_text()
        bad = [line for line in log.splitlines()
               if ("ERROR" in line or "Traceback" in line or "does not provide device info" in line)
               and "deco_presence" in line]
        check("no errors from deco_presence in the HA log", not bad, "\n".join(bad[:5]))
        deco_errors = [line for line in (config_dir / "fake_deco.log").read_text().splitlines() if "Rejected" in line or "Unhandled" in line]
        check("fake Deco never rejected a malformed request", not deco_errors, "\n".join(deco_errors[:5]))
    finally:
        hass.stop()
        deco_proc.terminate()
        deco_proc.wait(10)
        await hass.session.close()
        if not keep and not failures:
            shutil.rmtree(config_dir, ignore_errors=True)

    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} CHECK(S) FAILED: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="keep the HA config dir afterwards")
    sys.exit(asyncio.run(main(parser.parse_args().keep)))
