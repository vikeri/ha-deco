# Deco Presence

A presence-only Home Assistant integration for TP-Link Deco mesh routers. It
creates one `device_tracker` per client on your Deco network and reports whether
that device is `home` (connected) or `not_home`. Nothing else.

This is a stripped-down fork of [dkwolf1/ha-deco](https://github.com/dkwolf1/ha-deco).
Everything except client presence tracking was removed: sensors, switches,
buttons, services (reboot, block, rename, system log download), syslog
forwarding, Wi-Fi optimization (and its runtime-installed `pydeco-tmp`/SSH
dependency), diagnostics, and trackers for the Deco nodes themselves.

The domain is `deco_presence`, so it can be installed alongside the original
`tplink_deco` integration and never shares entities or config with it.

## What it talks to

Only your main Deco, over its local web API, using the owner password you
enter. It calls exactly these endpoints: `login` (keys, auth, login),
`admin/device?form=device_list`, `admin/client?form=client_list`, and
`admin/system?form=logout` on unload. The only dependency is `pycryptodome`.

## Installation

### HACS (custom repository)

1. HACS → ⋮ → **Custom repositories** → add `https://github.com/vikeri/ha-deco`,
   category **Integration**.
2. Install **Deco Presence** and restart Home Assistant.

### Manual

Copy `custom_components/deco_presence/` from this branch into
`<config>/custom_components/deco_presence/` and restart Home Assistant.

## Configuration

**Settings → Devices & services → Add integration → Deco Presence.**

- **Host**: the main Deco's admin URL, e.g. `http://192.168.68.1`. Some
  firmware uses `https`.
- **Username / password**: leave the username as `admin` and use the Deco
  **owner** password. Manager accounts do not work. Logging in as owner in the
  Deco app logs this integration out (and vice versa); it re-logs in
  automatically, but a separate manager account for the app avoids the churn.
- **Seconds between client updates**: how often clients are polled.
- **Seconds between Deco node list updates**: how often the list of Deco nodes
  is refreshed (`0` = only at startup).
- **Consider home**: seconds a client may be missing before it becomes
  `not_home`. Phones drop off Wi-Fi when idle, so don't set this too low.
- **Link client trackers to devices by MAC address**: attach trackers to
  existing HA devices with the same MAC.
- **Enable trackers for new clients**: Home Assistant disables router trackers
  for MACs it doesn't already know. Turn this on to enable every new client's
  tracker automatically; otherwise enable the ones you care about manually.
- **Client name prefix / postfix**: added around client names.

### Timeout error

If you see many timeout errors, raise **Timeout seconds** or **Timeout error
retry count**. The Deco has its own internal timeout, so raising it further may
not help.

## Attributes

`ip`, `mac` (when not linked by MAC), `host_name`, `connection_type`,
`interface`, `deco_device` and `deco_mac` (the node the client is connected to).

## Development

```bash
python -m pytest tests/          # unit tests
python e2e/run_e2e.py            # real Home Assistant + a strict fake Deco
```

`e2e/run_e2e.py` starts Home Assistant with this integration and
`e2e/fake_deco.py`, which implements the Deco's encrypted LuCI protocol
(RSA-signed AES sessions, cookie + stok). It drives the config flow, presence
changes, consider_home, restarts and removal through Home Assistant's own APIs.
