# Couchside: Decky Loader plugin

Install and manage the [Couchside](https://couchside.tv) service on your Steam Deck
or SteamOS / Bazzite box without leaving Game Mode. The plugin also shows the
phone pairing QR right in the Quick Access Menu.

Couchside turns your phone into your box's dashboard, remote console, and game
controller ([App Store](https://apps.apple.com/app/id6786884115) ·
[Google Play](https://play.google.com/store/apps/details?id=com.ets3d.rescueremote)).
The box side is a tiny, dependency-free Python service; this plugin installs and
supervises it for you.

## What it does

- One-tap install / update of the service. It ships bundled with the plugin, so
  nothing is downloaded. The install writes it to `~/.local/opt/couchside`,
  enables `couchside.service`, and installs the scoped, `visudo`-validated
  sudoers rule plus the `/dev/uinput` udev rule the virtual gamepad needs.
  It is a faithful port of the box installer (`install.sh`), minus the terminal.
- Pairing QR in Game Mode: scan it with your phone. Host, port, and token are
  shown alongside it.
- Status: running state, service version, port.
- Manage: restart the service, regenerate the token, uninstall.

The plugin backend runs as root (`"flags": ["root"]` in `plugin.json`) so it can
place the systemd unit and sudoers rule. The service itself runs as your desktop
user (`deck` / `bazzite`).

## Couchside Portal (optional beta)

A Portal-capable Decky release includes the signed setup files. It leaves
Portal off on a new installation. Select each supported device in the paired
Couchside phone app and open **Setup → Add-ons → Couchside Portal**. Approve
installation on that device to download the runtime. Existing pairings and
Steam shortcuts stay in place during a Decky update.

For a supported Bazzite NVIDIA host without a monitor, sign in to Steam
locally first. Run `couchside portal headless` in a terminal as the gaming
user. If Decky installed the agent without that command, run this instead.

```sh
/usr/bin/python3 -IB "$HOME/.local/opt/couchside/couchsided.py" --portal-headless
```

Enter the temporary approval code in the paired phone app on that same
host's Portal card. Keep the code on your devices. If an update waits for
a session, disconnect and close Portal, then use **Re-install / update**
in Decky.

## Virtual Controller (Beta)

Install or update Couchside on both devices. Use agent 2.9.146 or newer on the receiving SteamOS or Bazzite PC and the handheld. On the handheld, open **Quick Access → Decky → Couchside → Virtual Controller → Install & open**. The agent verifies the signed add-on and adds a Steam shortcut as your gaming account. First setup needs internet access. Confirm **Add to Steam** if prompted.

Choose your PC in **Find a PC**. Only enter the six-digit TV PIN if the check codes on both screens match. Tap **Connect** to start sending controls. Tap **Disconnect** before switching PCs. Future sessions can start from **Library → Non-Steam → Couchside Virtual Controller**. Phone pairing is optional.

## Status

Released and in active use. The plugin ships signed releases (`SHA256SUMS.sig`,
verified against the maintainer's offline Ed25519 key) and can **update itself**
from GitHub, panel-side. The bundled Couchside service lives in `defaults/` and
is refreshed on load, so a Decky box tracks the same service version as an
`install.sh` box — when the plugin is present, `install.sh` stands down and lets
the plugin own the install rather than fighting it.

## Build

Requires Node ≥ 16.14 and pnpm v9.

```sh
pnpm install
pnpm run build     # -> dist/index.js
```

Copy the plugin folder (or symlink) into `~/homebrew/plugins/Couchside` on the
device to test, or use Decky's developer mode.

## Repo layout

```
plugin.json        Decky manifest (name, root flag, store metadata)
main.py            Python backend: install / status / pairing / restart / uninstall
src/index.tsx      Quick Access panel (React, @decky/ui)
defaults/          bundled service: couchsided.py + couchside.service
package.json        build config (@decky/rollup)
```

## Submitting to the Decky store

PR this repo as a submodule to
[`decky-plugin-database`](https://github.com/SteamDeckHomebrew/decky-plugin-database),
bumping `version` in `package.json`. The `LICENSE` (MIT) is included as required.

## License

MIT © 2026 Taylor Emery (ETS3D LLC). The bundled service is MIT; see the main
[couchside](https://github.com/emerytech/couchside) repo.
