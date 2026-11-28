"""Set up deco_presence in a throwaway Home Assistant against a REAL Deco.

Run it yourself (password from the environment; never printed):

    read -s -x DECO_PASSWORD        # fish  (bash: read -s DECO_PASSWORD; export DECO_PASSWORD)
    /tmp/deco-venv-2611/bin/python e2e/real_ha_check.py [https://192.168.68.1]

Starts `hass` from this venv with a temporary config dir, runs the real
config flow, prints the result and how many trackers are home, then removes
the entry (which logs out of the Deco). Prints no names, MACs or tokens.
"""

import asyncio
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_e2e import REPO, Hass, wait_for  # noqa: E402


async def main() -> int:
    password = os.environ.get("DECO_PASSWORD")
    if not password:
        sys.exit("Set DECO_PASSWORD first.")
    host = sys.argv[1] if len(sys.argv) > 1 else "https://192.168.68.1"

    config_dir = Path(tempfile.mkdtemp(prefix="deco-presence-real-"))
    (config_dir / "custom_components").mkdir()
    os.symlink(REPO / "custom_components" / "deco_presence", config_dir / "custom_components" / "deco_presence")
    (config_dir / "configuration.yaml").write_text(
        """
homeassistant:
  name: real-check
  time_zone: UTC
  country: SE
http:
  server_host: 127.0.0.1
  server_port: 18123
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
    hass = Hass(config_dir)
    try:
        hass.start()
        await hass.wait_ready()
        await hass.onboard()
        _, flow = await hass.req("POST", "/api/config/config_entries/flow", {"handler": "deco_presence"})
        _, res = await hass.req(
            "POST",
            f"/api/config/config_entries/flow/{flow['flow_id']}",
            {
                "host": host, "username": "admin", "password": password,
                "interval_seconds": "30", "device_list_interval": 30, "consider_home": 180,
                "timeout_error_retries": 1, "timeout_seconds": 30, "verify_ssl": False,
                "link_client_devices": True, "enable_new_client_trackers": True,
            },
        )
        if res.get("type") != "create_entry":
            detail = re.sub(r"stok=[^/?&'\"\s]*", "stok=<redacted>", str(res.get("description_placeholders") or ""))
            print(f"SETUP FAILED: errors={res.get('errors')} {detail}")
            return 1
        print("SETUP OK")
        entry_id = res["result"]["entry_id"]

        async def trackers():
            reg = await hass.entity_registry()
            return reg if reg else None

        await wait_for(trackers, 45)
        await asyncio.sleep(5)
        _, states = await hass.req("GET", "/api/states")
        ours = [s for s in states if s["entity_id"].startswith("device_tracker.") and "deco_mac" in s["attributes"]]
        home = sum(1 for s in ours if s["state"] == "home")
        print(f"trackers={len(ours)} home={home} not_home={len(ours) - home}")
        await hass.req("DELETE", f"/api/config/config_entries/entry/{entry_id}")
        return 0
    finally:
        hass.stop()
        await hass.session.close()
        log = (config_dir / "home-assistant.log")
        if log.exists():
            lines = [re.sub(r"stok=[^/?&'\"\s]*", "stok=<redacted>", l) for l in log.read_text().splitlines()
                     if "deco_presence" in l and ("ERROR" in l or "403" in l or "WARNING" in l)]
            for line in lines[:15]:
                print("  log:", line[:220])
        shutil.rmtree(config_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
