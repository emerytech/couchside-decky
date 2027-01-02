"""
Couchside Decky Loader plugin backend.

Runs as ROOT (see plugin.json "flags": ["root"]) so it can install the systemd
unit, the scoped sudoers rule, and the /dev/uinput udev rule without a terminal.
The Couchside *service* itself still runs as the desktop user (deck / bazzite);
this backend just puts the files in place, chowns them, and enables the service.

This is a faithful port of the box installer (install.sh) MINUS the pieces a
Game-Mode plugin doesn't need: the Steam "Pair Phone" shortcut / shortcuts.vdf
hack and the terminal QR (the plugin panel shows the QR itself).

Frontend-callable methods:
    install()            -> {ok, error?}          full install / upgrade (idempotent)
    status()             -> {installed, running, port, agent_version?}
    open_virtual_controller() -> {ok, error?} install and open the handheld Steam shortcut
    get_pairing()        -> {ok, host, port, token, pair_url}
    restart_agent()      -> {ok, error?}
    regenerate_token()   -> {ok, token, error?}
    uninstall(purge)     -> {ok, error?}          purge=True also drops token+sudoers
    check_update()       -> {ok, current, latest?, update_available, error?}
    self_update()        -> {ok, updated?, version?, error?}  verified plugin self-update
"""

import base64
import errno
from pathlib import Path
import hashlib
import json
import time
import asyncio
import os
import pwd
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import tarfile
import tempfile
import urllib.request

try:
    import decky  # provided by Decky Loader at runtime
    log = decky.logger
except Exception:  # pragma: no cover - lets the file import outside Decky
    import logging
    log = logging.getLogger("couchside")

# ---- paths (mirror install.sh) -------------------------------------------
PORT_DEFAULT = 8787
ETC_DIR = "/etc/couchside"
TOKEN_FILE = f"{ETC_DIR}/token"
# config.json lives in a USER-OWNED state dir, NOT the root-owned ETC_DIR.
# The agent runs as the desktop user and rewrites this file whenever the phone
# saves a setting — TV pairings, the guide-hold trigger. Kept in ETC_DIR it was
# unwritable, so every such save failed with a 500 "could not persist config:
# Permission denied" that the user could do nothing about. install.sh hit this
# exact bug and moved to /var/lib (see its own note at the migration step); this
# plugin never got the same fix, so Decky-only installs stayed broken.
#
# Root ownership was not buying protection here: nothing the agent exposes over
# HTTP writes `actions`, `units`, or `allow_app_*`. The only config writers are
# the TV-pairing endpoints and the guide setting. So it blocked legitimate saves
# while stopping nothing. The privileged surface is the SUDOERS file and the
# fixed-arg journal wrapper, which stay root-owned in ETC_DIR.
STATE_DIR = "/var/lib/couchside"
CONFIG_FILE = f"{STATE_DIR}/config.json"
# Where pre-fix Decky installs kept it; migrated on install and on plugin load.
LEGACY_CONFIG = f"{ETC_DIR}/config.json"
# Fixed-arg, root-owned journal wrapper the sudoers rule grants (no wildcards);
# it validates its inputs so --file/--directory can't be injected. Mirrors
# install.sh. Lives in the root-owned ETC_DIR (user can execute, not modify).
JOURNAL_WRAPPER = f"{ETC_DIR}/couchside-journal"
# zz- prefix is LOAD-BEARING: sudoers.d applies lexically and sudoers is
# last-match-wins — a "wheel" file ("(ALL) ALL", password) sorting after a
# plain "couchside" file silently shadowed every NOPASSWD grant on a real box.
# zz- makes our fixed-argument rules the winning (last) match.
SUDOERS_FILE = "/etc/sudoers.d/zz-couchside"
SUDOERS_FILE_LEGACY = "/etc/sudoers.d/couchside"
UNIT_DST = "/etc/systemd/system/couchside.service"
UINPUT_UDEV = "/etc/udev/rules.d/99-couchside-uinput.rules"
UINPUT_MODLOAD = "/etc/modules-load.d/couchside-uinput.conf"
RTC_UDEV = "/etc/udev/rules.d/99-couchside-rtc.rules"
WOL_LINK = "/etc/systemd/network/50-couchside-wol.link"

# Pre-rename installs to retire: "etc_dir|unit|sudoers".
OLD_INSTALLS = [
    ("/etc/rescue-agent", "rescue-agent.service", "/etc/sudoers.d/rescue-agent"),
    ("/etc/couchpilot", "couchpilot.service", "/etc/sudoers.d/couchpilot"),
]

# ---- self-update ----------------------------------------------------------
# The plugin updates ITSELF from GitHub releases. Trust model matches
# install.sh: a release is only accepted if its SHA256SUMS is signed by the
# maintainer's OFFLINE Ed25519 key (below — same key install.sh embeds).
# Unsigned or tampered releases are rejected outright; there is deliberately
# NO checksum-only fallback here, because this code runs as root.
UPDATE_REPO = "emerytech/couchside-decky"
RELEASE_API = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
RELEASE_PUBKEY_PEM = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA+9aBnheHC7N3J9JNfkP2PoBf89SCkBxmqlZ/2lrcwGA=
-----END PUBLIC KEY-----
"""
RELEASE_PUBKEY_PEM_BACKUP = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAtW4oYkhFGiWZ8nM8u3ldwecPekFQHdabdTI807VoUmE=
-----END PUBLIC KEY-----
"""
# Tarball is ~2 MB; anything past this is wrong and gets cut off mid-stream.
UPDATE_MAX_BYTES = 30 * 1024 * 1024
UPDATE_TIMEOUT_S = 30

# Decky's bundled Python can have OpenSSL defaults pointing at build-host
# paths. Use the host's managed trust store for GitHub and its asset CDN.
_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # SteamOS, Debian
    "/etc/pki/tls/certs/ca-bundle.crt",   # Bazzite, Fedora
    "/etc/ca-certificates/extracted/tls-ca-bundle.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/cert.pem",
)

# Written to JOURNAL_WRAPPER (root:root 0755) at install. Kept byte-identical to
# install.sh's copy: a fixed-arg wrapper so the sudoers grant on THIS script
# (not journalctl) can't be used to read arbitrary files as root.
_JOURNAL_WRAPPER_SRC = """#!/usr/bin/env bash
# couchside-journal <unit> <lines>: read ONE system unit's journal, safely.
# The Couchside sudoers rule grants ONLY this script. It validates its inputs
# and calls journalctl with a fixed option set, so --file/--directory can never
# be injected (arbitrary-file read as root) the way a wildcard rule on
# journalctl itself would allow.
set -euo pipefail
unit="${1:-}"
lines="${2:-200}"
# Unit: a strict systemd unit name — no leading dash, slash, space, or option.
case "$unit" in
    ''|-*|*/*|*[[:space:]]*) echo "couchside-journal: invalid unit" >&2; exit 2 ;;
esac
case "$unit" in
    *.service|*.socket|*.target|*.timer|*.mount|*.scope|*.slice|*.path|*.device|*.swap|*.automount) : ;;
    *) echo "couchside-journal: invalid unit" >&2; exit 2 ;;
esac
# Lines: positive integer, clamped to 1..2000.
case "$lines" in ''|*[!0-9]*) lines=200 ;; esac
if [ "$lines" -lt 1 ]; then lines=1; fi
if [ "$lines" -gt 2000 ]; then lines=2000; fi
exec journalctl -u "$unit" -n "$lines" --no-pager -o short-iso
"""


def _plugin_dir() -> str:
    return os.environ.get("DECKY_PLUGIN_DIR", os.path.dirname(os.path.abspath(__file__)))


def _install_saber_sounds(pdir, pw):
    """Install packaged defaults as the player, preserving all custom cue files."""
    dest = os.path.join(pw.pw_dir, ".local", "share", "couchside", "bundled-crimson-saber")
    identity = dict(user=pw.pw_uid, group=pw.pw_gid, extra_groups=[])
    subprocess.run(["mkdir", "-p", dest], check=True, **identity)
    for cue in ("ignition", "deactivation", "deactivation-menu"):
        name = cue + ".wav"
        with open(os.path.join(pdir, "defaults", "crimson-saber", name), "rb") as source:
            subprocess.run(["install", "-m", "0644", "/dev/stdin", os.path.join(dest, name)],
                           stdin=source, check=True, **identity)


_PORTAL = ("portal_addon.py", "portal_display.py", "portal_shortcut.py", "portal-release.json")
_PROOF = ("portal-SHA256SUMS", "portal-SHA256SUMS.sig")
_MENU = "controller_menu.py"


def _bundle_file(path, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 < info.st_size <= limit or info.st_mode & 0o022):
        raise ValueError(f"Unsafe bundled service file: {path.name}")
    return path.read_bytes()


def _verified_agent(defaults):
    """The Decky archive authenticates the plugin. Recheck the Linux proof too,
    binding every helper and the Portal catalog to the exact bundled daemon.
    All inputs come from the plugin, never the user's installation directory.
    """
    defaults = Path(defaults)
    if os.path.lexists(defaults/"Couchside-Portal.tar"):
        raise ValueError("Portal runtime must not be bundled with Decky")
    files = {"couchsided.py": _bundle_file(defaults/"couchsided.py", 16 << 20)}
    if not any(os.path.lexists(defaults/name) for name in (*_PORTAL, *_PROOF, _MENU)):
        return files  # older agent release without Portal support
    sums = _bundle_file(defaults/_PROOF[0], 65536)
    signature = _bundle_file(defaults/_PROOF[1], 64)
    with tempfile.TemporaryDirectory() as tmp:
        manifest, sig = Path(tmp)/"sums", Path(tmp)/"sig"
        manifest.write_bytes(sums)
        sig.write_bytes(signature)
        key = _verify_sums(tmp, manifest, sig)
    hashes = {}
    for line in sums.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9][a-zA-Z0-9._-]*)", line)
        if not match or match[2] in hashes:
            raise ValueError("Invalid signed checksum manifest")
        hashes[match[2]] = match[1]
    if _MENU in hashes or os.path.lexists(defaults/_MENU):
        files[_MENU] = _bundle_file(defaults/_MENU, 1 << 20)
    if _MENU not in files or any(name in hashes or os.path.lexists(defaults/name) for name in _PORTAL):
        for name in _PORTAL:
            files[name] = _bundle_file(defaults/name, 2048 if name.endswith(".json") else 1 << 20)
    for name, data in files.items():
        if hashlib.sha256(data).hexdigest() != hashes.get(name):
            raise ValueError(f"Bundled service checksum mismatch: {name}")
    if "portal-release.json" not in files:
        return files
    catalog = json.loads(files["portal-release.json"], object_pairs_hook=list)
    if (len(catalog) != 6 or dict(catalog).get("key") != hashlib.sha256(key).hexdigest()
            or ("Couchside-Portal.tar" in hashes and
                dict(catalog).get("archive") != hashes["Couchside-Portal.tar"])):
        raise ValueError("Unexpected Portal release or signing key")
    return files


def _install_agent(pdir, pw, *, manual):
    """Only a privilege-dropped worker may inspect or write the home tree."""
    if (not _MIN_HUMAN_UID <= pw.pw_uid < _MAX_HUMAN_UID or pw.pw_gid <= 0
            or not os.path.isabs(pw.pw_dir) or pw.pw_dir == "/"
            or (os.path.exists(UNIT_DST) and _service_user() != pw.pw_name)):
        raise RuntimeError("Sign in to the account that runs Couchside.")
    defaults = Path(pdir)/"defaults"
    files = _verified_agent(defaults)
    if manual:
        for name in ("couchside-screensaver.sh", "steam-grid/screensaver-portrait.png",
                     "steam-grid/screensaver-landscape.png", "steam-grid/screensaver-logo.png"):
            if os.path.lexists(defaults/name):
                files[name] = _bundle_file(defaults/name, 4 << 20)
    payload = {name: base64.b64encode(data).decode("ascii") for name, data in files.items()}
    # Decky may put the plugin under a root-only parent. Pass the reviewed
    # worker and validated bytes directly, with a clean subprocess environment.
    worker = _bundle_file(defaults/"agent_refresh.py", 65536).decode()
    result = subprocess.run(
        ["/usr/bin/python3", "-IBS", "-c", worker, "install" if manual else "refresh"],
        input=json.dumps(payload).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd="/", env={"HOME": pw.pw_dir, "PATH": "/usr/bin:/bin"}, timeout=30,
        user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], umask=0o077)
    if result.returncode == 3:
        raise RuntimeError("Close Portal and disconnect any active session, then retry.")
    if result.returncode == 4:
        raise RuntimeError("Keeping a private Portal registration. Use its original installer.")
    if result.returncode not in (0, 10):
        raise RuntimeError("Could not safely refresh the Couchside installation.")
    return result.returncode == 10  # daemon or companion set changed


def _ver_tuple(v: str):
    """A comparable tuple from a dotted version like "2.8.1". Non-numeric trailers
    (e.g. "2.8.1-rc1") are dropped so the numeric core still compares sanely."""
    parts = []
    for chunk in str(v).split("."):
        num = ""
        for ch in chunk:
            if ch.isdigit():
                num += ch
            else:
                break
        parts.append(int(num) if num else 0)
    return tuple(parts)


def _ver_gt(a: str, b: str) -> bool:
    """True if version a is strictly newer than version b."""
    return _ver_tuple(a) > _ver_tuple(b)


# Regular login accounts. System accounts (sddm's greeter uid 958, gdm, nobody)
# own the seat while a box sits at a login screen and must never be picked as
# "the desktop user". Module-level so the tests can lower it on hosts whose
# regular users start below 1000 (macOS uses 501).
_MIN_HUMAN_UID = 1000
_MAX_HUMAN_UID = 60000


def _is_human_account(name) -> bool:
    """True for an existing regular login account (UID_MIN..UID_MAX)."""
    if not name:
        return False
    try:
        uid = pwd.getpwnam(name).pw_uid
    except KeyError:
        return False
    return _MIN_HUMAN_UID <= uid < _MAX_HUMAN_UID


def _service_user():
    """The account couchside.service runs as -- User= in the unit this plugin or
    install.sh rendered -- i.e. the account that must be able to READ the token.
    None when the unit is absent/unreadable or names a non-human account.
    UNIT_DST lives in root-owned /etc/systemd/system, so it is trustworthy here."""
    try:
        with open(UNIT_DST) as f:
            for line in f:
                line = line.strip()
                if line.startswith("User="):
                    name = line[len("User="):].strip()
                    return name if _is_human_account(name) else None
    except OSError:
        pass
    return None


def _seat_owner() -> str:
    """The user who owns the active graphical seat, per loginctl. Empty string if
    it can't be determined unambiguously. This is the box's real desktop user and
    the only trustworthy signal on a multi-user box — we grant that user
    passwordless sudo + the input group, so we must not guess who it is."""
    try:
        p = _run(["loginctl", "list-sessions", "--no-legend"])
        if p.returncode != 0:
            return ""
        # Prefer an active graphical seat session; fall back to any session on a
        # seat. Collect the owning users so we can refuse to guess if ambiguous.
        active_seat, seat_users = "", set()
        for line in p.stdout.splitlines():
            sid = line.split()[0] if line.split() else ""
            if not sid:
                continue
            d = {}
            s = _run(["loginctl", "show-session", sid,
                      "-p", "Name", "-p", "Active", "-p", "Seat", "-p", "Type", "-p", "Class"])
            if s.returncode != 0:
                continue
            for kv in s.stdout.splitlines():
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    d[k] = v
            name, seat = d.get("Name", ""), d.get("Seat", "")
            if not name or not seat:  # no seat => not a graphical local session
                continue
            # A login GREETER (or lock screen) owns the seat while nobody is
            # logged in -- MEASURED on Bazzite 44 after autologin failed: the
            # only seat session was sddm's greeter, Active=yes, Type=wayland, so
            # "sddm" came back as the desktop user. Only user-class sessions
            # count (an empty Class is an older systemd; keep those).
            if d.get("Class", "") not in ("", "user"):
                continue
            seat_users.add(name)
            if d.get("Active") == "yes" and d.get("Type") in ("x11", "wayland", "mir"):
                active_seat = name
        if active_seat:
            return active_seat
        # No clearly-active graphical session: only trust it if exactly one user
        # owns a seat; otherwise stay silent so the caller aborts rather than guess.
        if len(seat_users) == 1:
            return next(iter(seat_users))
        return ""
    except Exception:
        return ""


def _target_user() -> str:
    """The desktop user the service runs as — the one we grant passwordless sudo and
    the input group. Resolve it from an authoritative source, never a guess:
      1. DECKY_USER if set and a real account.
      2. The owner of the active graphical seat (loginctl).
    The deck/bazzite fast-path is used ONLY when it agrees with one of those; on a
    multi-user box, picking an arbitrary /home user would grant privesc to the
    wrong account, so if the source is ambiguous we raise instead of guessing."""
    def _valid(name: str) -> bool:
        # A real REGULAR account: a system account (e.g. the display manager's
        # greeter user) would get the passwordless-sudo grant and the token.
        return _is_human_account(name)

    u = os.environ.get("DECKY_USER")
    if _valid(u):
        return u

    seat = _seat_owner()
    if _valid(seat):
        # deck/bazzite fast-path only if it matches the real seat owner.
        return seat

    raise RuntimeError(
        "couchside: cannot determine the desktop user (DECKY_USER unset and no "
        "unambiguous active graphical seat from loginctl). Refusing to guess — "
        "set DECKY_USER to the intended account and retry, so passwordless sudo "
        "and the input group are never granted to the wrong user.")


def _run(cmd, check=False):
    """Run cmd and return the CompletedProcess. check=True raises RuntimeError
    on nonzero exit; otherwise never raises, so callers can probe .returncode
    directly."""
    log.info("couchside: run %s", " ".join(cmd))
    # Decky's plugin loader is a PyInstaller bundle: it points LD_LIBRARY_PATH at
    # its own bundled libs (an older libcrypto), and we inherit that. A system
    # binary like systemctl then links the wrong libcrypto and dies before it
    # does anything ("OPENSSL_3.4.0 not found"). Hand the child the pre-bundle
    # library path (LD_LIBRARY_PATH_ORIG if PyInstaller saved one, else drop the
    # var) so it loads the OS libraries instead.
    env = dict(os.environ)
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if orig is not None:
        env["LD_LIBRARY_PATH"] = orig
    else:
        env.pop("LD_LIBRARY_PATH", None)
    p = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if check and p.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed ({p.returncode}): {p.stderr.strip()}")
    return p


def _chown(path, uid, gid, recursive=False):
    os.chown(path, uid, gid)
    if recursive and os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                # follow_symlinks=False so a dangling link chowns the link
                # itself instead of chasing a missing target; skip anything
                # that vanished between the walk and the chown.
                try:
                    os.chown(os.path.join(root, name), uid, gid,
                             follow_symlinks=False)
                except FileNotFoundError:
                    pass


def _open_virtual_controller():
    """Only the installed agent handles signed downloads and the Steam shortcut.

    The plugin runs as root and the user can change the file in their home.
    Drop all Decky privileges before even checking the agent. Neither the
    command, target user nor any path comes from the renderer.
    """
    try:
        user = _target_user()
        pw = pwd.getpwnam(user)
        if (not _MIN_HUMAN_UID <= pw.pw_uid < _MAX_HUMAN_UID or pw.pw_gid <= 0
                or pw.pw_name != user or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user)
                or pw.pw_dir not in ("/home/" + user, "/var/home/" + user)):
            return {"ok": False, "error": "Sign in to the handheld’s gaming account first."}
        owner = _service_user()
        if not owner:
            return {"ok": False, "error": "Install the Couchside service first."}
        if owner != user:
            return {"ok": False, "error": "Sign in to the account that runs Couchside."}
        runtime = "/run/user/%d" % pw.pw_uid
        env = dict(HOME=pw.pw_dir, USER=user, LOGNAME=user, PATH="/usr/bin:/bin",
                   XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS="unix:path=" + runtime + "/bus")
        agent = os.path.join(pw.pw_dir, ".local", "opt", "couchside", "couchsided.py")
        # No inherited loader libraries, shell, root groups, or forwarding
        # arbitrary subprocess output into the Quick Access panel or journal.
        for action, limit in (("check", 8), ("open", 115)):
            result = subprocess.run(
                ["/usr/bin/python3", "-IB", agent, "--handheld-launcher", action],
                user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], umask=0o077, cwd="/",
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=limit)
            if result.returncode == 2:
                return {"ok": False, "error": "Update the plugin and use Re-install / update for Couchside 2.9.146 or later."}
            if result.returncode and action == "check":
                return {"ok": False, "error": "Use a supported SteamOS or Bazzite handheld in sender mode."}
            if result.returncode:
                return {"ok": False, "error": "Check Steam sign-in, internet access and handheld support, then retry."}
        return {"ok": True}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Setup timed out. Check Library → Non-Steam before retrying."}
    except (KeyError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        return {"ok": False, "error": "Check the signed-in account and Couchside installation."}


def _controller_health(port, running):
    if not running:
        return {"state": "service_stopped"}
    token = _read_token(TOKEN_FILE) or _read_token(_token_mirror(), strict=True)
    if token:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/controller-health",
                headers={"Authorization": "Bearer " + token})
            # Never route a local pairing token through an environment proxy.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=2) as r:
                result = json.loads(r.read(4096))
            allowed = {"device_missing", "access_denied", "creation_failed", "accessible", "unknown"}
            if isinstance(result, dict) and result.get("state") in allowed:
                return {"state": result["state"]}
        except Exception:
            pass
    # Root's access and Unix mode bits cannot establish the service's actual
    # access (ACLs, supplementary groups, sandboxing). Do not guess denied.
    try:
        os.stat("/dev/uinput")
    except FileNotFoundError:
        return {"state": "device_missing"}
    except OSError:
        pass
    return {"state": "unknown"}


def _uinput_ready() -> bool:
    """Whether /dev/uinput exists and is writable by the TARGET user. This
    backend runs as root (os.access would always say yes), so decide from the
    node's owner/group/mode against the user's uid + group membership."""
    try:
        import grp, stat
        st = os.stat("/dev/uinput")
        user = _target_user()
        pw = pwd.getpwnam(user)
        # gather the user's group ids (primary + supplementary)
        gids = {pw.pw_gid}
        for g in grp.getgrall():
            if user in g.gr_mem:
                gids.add(g.gr_gid)
        mode = st.st_mode
        if st.st_uid == pw.pw_uid and (mode & stat.S_IWUSR):
            return True
        if st.st_gid in gids and (mode & stat.S_IWGRP):
            return True
        if mode & stat.S_IWOTH:
            return True
        return False
    except Exception:
        return False


def _render_unit(user: str, uid: int, exec_path: str) -> str:
    """Render defaults/couchside.service, which is SYNCED VERBATIM from
    couchside's agent/couchside.service — the same template install.sh uses.

    Keeping one template is the point: this plugin used to carry its own copy,
    and when install.sh moved config.json to a user-owned path (so the non-root
    agent could actually write it) the plugin's copy never learned about it.
    Decky-only boxes were left unable to save a single setting. Syncing the file
    means an install-layout change reaches Decky automatically instead of via
    someone noticing.

    Four placeholders, all of which MUST be substituted:
      __USER__   desktop user the service runs as
      __UID__    that user's uid (XDG_RUNTIME_DIR)
      __EXEC__   resolved daemon path. NOT /home/<user>/... — the home can live
                 at /var/home (Bazzite/ostree), be systemd-homed, or come from
                 LDAP, so the real path is injected rather than assumed.
      __CONFIG__ user-owned config path (see CONFIG_FILE)
    """
    pdir = _plugin_dir()
    with open(os.path.join(pdir, "defaults", "couchside.service")) as f:
        unit = f.read()
    unit = (unit.replace("__USER__", user)
                .replace("__UID__", str(uid))
                .replace("__EXEC__", exec_path)
                .replace("__CONFIG__", CONFIG_FILE))
    # Catch ANY remaining __PLACEHOLDER__ token, not just the four we know. The
    # template is synced from couchside main; if upstream adds a fifth field this
    # substitution does not fill, we must fail loudly here rather than write a
    # unit with a literal __NEW__ in its ExecStart and restart the box into it.
    leftover = re.findall(r"__[A-Z][A-Z0-9_]*__", unit)
    if leftover:
        raise RuntimeError("unit template has unsubstituted placeholders: %s"
                           % ", ".join(sorted(set(leftover))))
    return unit


def _execstart_has_config(unit_text: str) -> bool:
    """True when the unit's ExecStart actually passes --config.

    Deliberately inspects the ExecStart LINE, not the whole file: the template
    explains --config in a comment, so a naive `"--config" in text` would report
    True for a unit whose ExecStart lacks it and skip the repair.
    """
    for line in unit_text.splitlines():
        line = line.strip()
        if line.startswith("ExecStart") and "--config" in line:
            return True
    return False


# ---- scoped service restart grants ----------------------------------------
# Keep the exact argv in sync with install.sh's detached update path. A
# blocking restart kills the updater in the service's own control group.
_RESTART_AGENT = "/usr/bin/systemctl restart --no-block couchside.service"
_RESTART_LOADER = "/usr/bin/systemctl restart plugin_loader"
_DECKY_HEADER = "# couchside: passwordless sudo for EXACTLY the service's privileged commands."


def _sudoers_opted_out():
    # Decky-only and older installs have no manifest. The user-owned manifest
    # can veto a repair, but can never supply a username, grant or path.
    try:
        fd = os.open(os.path.join(STATE_DIR, "install-manifest"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as manifest:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        data = manifest.read(4097)
    return (len(data) > 4096 or b"token_canonical" not in data.splitlines()
            or b"sudoers_grant" not in data.splitlines())


def _policy_file(path):
    """Snapshot only ordinary root-owned files in protected system directories."""
    parent = os.lstat(os.path.dirname(path))
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & 0o022:
        raise PermissionError(f"untrusted parent of {path}")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != 0
            or st.st_gid != 0 or st.st_mode & 0o022
            or (path != UNIT_DST and stat.S_IMODE(st.st_mode) != 0o440)):
        raise PermissionError(f"untrusted Couchside policy file: {path}")
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size


def _managed_grants(contents, user, prefix):
    # Recognize the historical Decky and install.sh templates. Never append
    # over a custom policy, an explicit denial, or another account's file.
    lines = contents.split("\n")
    if lines[0] not in (_DECKY_HEADER, _DECKY_HEADER.replace("service's", "agent's"),
                         f"# couchside: allow the Couchside agent (running as {user}, no TTY) to run"):
        raise ValueError("unrecognized Couchside sudoers header")
    grants = {line for line in lines if line and line != "#" and not line.startswith("# ")}
    allowed = {prefix + cmd for cmd in (
        "/usr/bin/systemctl reboot", "/usr/bin/systemctl poweroff",
        "/usr/bin/systemctl suspend", "/usr/bin/systemctl restart sddm",
        "/usr/bin/systemctl restart plasmalogin", JOURNAL_WRAPPER,
        "/usr/bin/tee /etc/sddm.conf.d/zz-couchside-session.conf",
        "/usr/bin/tee /etc/sddm.conf.d/zzz-couchside-session.conf",
        "/usr/bin/tee /etc/plasmalogin.conf.d/zzz-couchside-session.conf",
        _RESTART_AGENT, _RESTART_LOADER)}
    if (prefix + "/usr/bin/systemctl reboot" not in grants or
            prefix + "/usr/bin/systemctl poweroff" not in grants or not grants <= allowed):
        raise ValueError("unrecognized Couchside sudoers rules")
    return grants


def _reconcile_sudoers(install_user=None):
    """Create grants on explicit first install, otherwise only repair existing ones.

    Return True only when the agent must refresh its cached Restart Decky action.
    The agent's own restart grant takes effect immediately on the next update.
    """
    if _sudoers_opted_out():
        return False
    paths = (UNIT_DST, SUDOERS_FILE, SUDOERS_FILE_LEGACY)
    before = tuple(_policy_file(path) for path in paths)
    unit, current, legacy = before
    if unit:
        if not current and not legacy:
            return False  # never recreate removed grants on reload or re-install
        user = _service_user()
        # A systemd drop-in can override the on-disk template.
        effective = _run(["systemctl", "show", "-p", "User", "--value", "couchside.service"],
                         check=True).stdout.strip()
        if not user or effective != user or (install_user and install_user != user):
            raise ValueError("cannot verify Couchside service account")
    elif not install_user or current or legacy:
        return False
    else:
        user = install_user
    # Reject sudoers syntax, including ALL and all-uppercase alias names.
    if (not _is_human_account(user) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user)
            or re.fullmatch(r"[A-Z][A-Z0-9_]*", user)):
        raise ValueError("invalid Couchside sudoers account")
    prefix = f"{user} ALL=(root) NOPASSWD: "
    loader, agent = prefix + _RESTART_LOADER, prefix + _RESTART_AGENT

    refresh_loader = False
    if unit:
        def read(path):
            with open(path, encoding="utf-8", newline="") as f:
                text = f.read(65537)
            if len(text) > 65536:
                raise ValueError("oversized Couchside sudoers file")
            return text, _managed_grants(text, user, prefix)

        text, grants = read(SUDOERS_FILE if current else SUDOERS_FILE_LEGACY)
        if current and legacy and not read(SUDOERS_FILE_LEGACY)[1] <= grants:
            raise ValueError("conflicting Couchside sudoers files")
        missing = [line for line in (loader, agent) if line not in grants]
        if not missing and not legacy:
            return False
        refresh_loader = loader in missing or not current
        if missing:
            text += ("" if text.endswith("\n") else "\n") + "\n".join(missing) + "\n"
    else:
        # Grant the fixed journal wrapper, never journalctl itself.
        text = "\n".join((_DECKY_HEADER, prefix + "/usr/bin/systemctl restart sddm",
                          prefix + "/usr/bin/systemctl reboot", prefix + "/usr/bin/systemctl poweroff",
                          prefix + "/usr/bin/systemctl suspend", loader, agent, prefix + JOURNAL_WRAPPER, ""))

    # A dotted staging name is ignored by sudoers.d until validation succeeds.
    fd, tmp = tempfile.mkstemp(prefix=".couchside-", dir=os.path.dirname(SUDOERS_FILE))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o440)
            os.fsync(fd)
        staged = _policy_file(tmp)
        _run(["visudo", "-cf", tmp], check=True)
        if (not staged or _policy_file(tmp) != staged or _sudoers_opted_out()
                or before != tuple(_policy_file(path) for path in paths)):
            raise RuntimeError("Couchside policy changed during validation")
        os.replace(tmp, SUDOERS_FILE)
        if legacy:
            os.remove(SUDOERS_FILE_LEGACY)
        log.info("couchside: installed verified restart grants")
    finally:
        if os.path.lexists(tmp):
            os.remove(tmp)
    return refresh_loader


# ---- root file I/O inside the USER-owned state dir -------------------------
# THIS BACKEND RUNS AS ROOT, and STATE_DIR is owned by the desktop user -- the
# same account every game, browser and the LAN-exposed agent run as. So root
# must never follow a symlink there (a planted `config.json -> /etc/shadow`
# would otherwise be chowned to the user on the next plugin load, i.e. every
# boot) and must never trust what it reads there. Everything below uses
# O_NOFOLLOW fds, fchown/fchmod on the fd, and temp-file + os.replace() writes
# (replace() swaps the directory entry, so a planted symlink is replaced, not
# followed).

# Token: /etc/couchside/token (TOKEN_FILE) is CANONICAL -- every rotation path
# writes it (regenerate_token below, `couchside new-token`, install.sh). The
# agent (>= 2.9.114) keeps a 0600 MIRROR at STATE_DIR/token, re-syncs it on every
# start and serves it when the canonical file is gone: a SteamOS update has
# dropped /etc/couchside wholesale while STATE_DIR survived. Same canonical/mirror
# contract as install.sh step (d)/(e0); on restore this plugin ranks the mirror
# above a leftover old-product token (it is the live pairing).
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,256}")
_TOKEN_MAX_BYTES = 4096


def _token_mirror() -> str:
    """The agent's fallback copy of the token. Resolved at call time from
    STATE_DIR so the tests can repoint the module globals."""
    return os.path.join(STATE_DIR, "token")


def _read_token(path, strict=False):
    """The token stored at `path`, or None when it is missing, empty, oversized,
    unreadable, not a regular file, or a symlink. Never raises.

    `strict` additionally requires the content to LOOK like a token. Use it for
    the user-writable mirror: without it, whatever a user-level process put
    there (say, a copy of a root-only file) would be laundered into the
    root-owned /etc/couchside/token."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, _TOKEN_MAX_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > _TOKEN_MAX_BYTES:
        return None
    tok = data.decode("utf-8", "replace").strip()
    if not tok or (strict and not _TOKEN_RE.fullmatch(tok)):
        return None
    return tok


def _write_private(path, data: str, uid: int, gid: int, mode: int = 0o600):
    """Atomically write `data` to `path` with `mode`, owned uid:gid from the
    first byte: a fresh temp file (O_CREAT|O_EXCL|O_NOFOLLOW, random name) in the
    same directory, fchmod/fchown on the open fd, fsync, then os.replace() onto
    `path`. Raises OSError; the temp file is removed on any failure."""
    d = os.path.dirname(path) or "."
    tmp = os.path.join(d, ".%s.%s.tmp" % (os.path.basename(path), secrets.token_hex(8)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        try:
            os.fchmod(fd, mode)
            os.fchown(fd, uid, gid)
            # surrogateescape round-trips arbitrary bytes read with the same
            # handler (the legacy-config migration copies a file verbatim).
            os.write(fd, data.encode("utf-8", "surrogateescape"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ensure_state_dir(uid: int, gid: int):
    """STATE_DIR, 0700 and owned by the desktop user (matching install.sh). The
    agent writes temp files INTO this directory and os.replace()s them, so the
    directory itself must be user-writable. /var/lib is root-owned, so the path
    itself cannot be a user-planted symlink. Raises OSError."""
    os.makedirs(STATE_DIR, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    os.chown(STATE_DIR, uid, gid)


def _sync_token_mirror(token: str, uid: int, gid: int) -> bool:
    """Make the mirror hold `token`. Best effort: the agent re-syncs it from the
    canonical file on every start, so a failure is logged, not raised."""
    try:
        _ensure_state_dir(uid, gid)
        _write_private(_token_mirror(), token + "\n", uid, gid)
        return True
    except OSError:
        log.exception("couchside: could not refresh the token mirror")
        return False


def _ensure_token(uid: int, gid: int) -> str:
    """Install-time token step; returns the token the box will serve.

    Order: canonical -> mirror -> an old product's token -> mint. When the
    canonical file is missing, the mirror IS the live token phones are paired
    to, so it must win over minting AND over a leftover old-product token.
    Then the canonical file is (re)written 0600 for the desktop user and the
    mirror refreshed to match. Never logs the token."""
    os.makedirs(ETC_DIR, exist_ok=True)
    token = _read_token(TOKEN_FILE)
    if token is not None:
        # Existing canonical: repair ownership/mode only. ETC_DIR is root-owned,
        # so the desktop user cannot have swapped this file for a symlink.
        os.chmod(TOKEN_FILE, 0o600)
        os.chown(TOKEN_FILE, uid, gid)
    else:
        token = _read_token(_token_mirror(), strict=True)
        if token is not None:
            log.info("couchside: %s was missing; restored it from %s "
                     "(existing pairings keep working)", TOKEN_FILE, _token_mirror())
        else:
            for old_etc, _, _ in OLD_INSTALLS:  # migrate an old product's token if present
                old = _read_token(os.path.join(old_etc, "token"))
                if old:
                    token = old
            if not token:
                token = secrets.token_hex(24)
        _write_private(TOKEN_FILE, token + "\n", uid, gid)
    _sync_token_mirror(token, uid, gid)
    return token


def _migrate_legacy_config(uid: int, gid: int) -> bool:
    """Ensure a user-owned config.json at CONFIG_FILE, migrating the legacy
    root-owned one if that is all the box has. Idempotent; safe to call on every
    install and every plugin load.

    Three cases, in order:
      1. CONFIG_FILE already exists -> only repair ownership. NEVER clobber it
         with the legacy copy; on a box that also ran install.sh this is the
         live config and the legacy file is a stale leftover.
      2. Only the legacy file exists -> move it across, preserving pairings.
      3. Neither -> do nothing; the caller writes a fresh default.

    Returns True when something changed.
    """
    changed = False
    try:
        # 0700 + user-owned, matching install.sh. The agent writes a temp file
        # into this DIRECTORY and os.replace()s it, so the directory itself must
        # be user-writable — a writable file in a root-owned dir is not enough.
        _ensure_state_dir(uid, gid)
    except OSError:
        log.exception("couchside: could not prepare %s", STATE_DIR)
        return False

    have_new = os.path.exists(CONFIG_FILE) and os.path.getsize(CONFIG_FILE) > 0
    have_old = os.path.exists(LEGACY_CONFIG) and os.path.getsize(LEGACY_CONFIG) > 0
    if not have_new and have_old:
        # NOT shutil.move: /etc and /var are different filesystems on SteamOS, so
        # move() falls back to a copy that OPENS the destination path -- and
        # os.path.exists() above is False for a dangling symlink, so root would
        # write through a planted `config.json -> anywhere`. Read the legacy file
        # (root-owned dir, trustworthy), write it via _write_private (os.replace
        # swaps a planted link instead of following it), then drop the legacy copy.
        try:
            with open(LEGACY_CONFIG, "rb") as f:
                data = f.read()
            _write_private(CONFIG_FILE, data.decode("utf-8", "surrogateescape"), uid, gid)
            os.unlink(LEGACY_CONFIG)
            log.info("couchside: migrated config %s -> %s (pairings preserved)",
                     LEGACY_CONFIG, CONFIG_FILE)
            changed = True
            have_new = True
        except OSError:
            log.exception("couchside: config migration failed")
    if have_new:
        # Repair ownership even when we did not move anything: a box installed by
        # an older plugin has a root-owned file the agent still cannot write.
        # Through an O_NOFOLLOW fd: this runs as root on every plugin load, and a
        # path-based chown would follow a planted `config.json -> /etc/shadow`
        # and hand that file to the user. A symlink or non-regular file is left
        # alone (the open raises ELOOP, logged below).
        try:
            fd = os.open(CONFIG_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    log.warning("couchside: %s is not a regular file; not touching it", CONFIG_FILE)
                else:
                    if st.st_uid != uid or st.st_gid != gid:
                        os.fchown(fd, uid, gid)
                        changed = True
                    if st.st_mode & 0o777 != 0o600:
                        os.fchmod(fd, 0o600)
                        changed = True
            finally:
                os.close(fd)
        except OSError as e:
            if e.errno == errno.ELOOP:
                # Expected refusal, not a crash: something replaced config.json
                # with a symlink. Leave it alone and say so plainly.
                log.warning("couchside: %s is a symlink; refusing to follow it as root",
                            CONFIG_FILE)
            else:
                log.exception("couchside: could not fix config ownership")
    return changed


def _read_port() -> int:
    try:
        with open(CONFIG_FILE) as f:
            return int(json.load(f).get("port") or PORT_DEFAULT)
    except Exception:
        return PORT_DEFAULT


def _lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # TEST-NET-1 (RFC 5737): unroutable on purpose, so this only picks the
        # outbound interface; no packet is actually sent.
        s.connect(("192.0.2.1", 9))
        ip = s.getsockname()[0]
        s.close()
        return "" if ip.startswith("127.") else ip
    except OSError:
        return ""


def _hostname_short() -> str:
    for p in ("/proc/sys/kernel/hostname", "/etc/hostname"):
        try:
            with open(p) as f:
                return f.read().strip().split(".")[0]
        except Exception:
            continue
    return "localhost"


def _gen_config(have_sddm: bool, have_kodi: bool) -> dict:
    units = []
    if have_sddm:
        units.append({"name": "sddm.service", "scope": "system"})
    units.append({"name": "couchside.service", "scope": "system"})
    actions, order = {}, []
    if have_sddm:
        actions["restart-session"] = {
            "label": "Restart Session",
            "description": "Restart the display session (sddm) to fix a wedged or black screen",
            "danger": "high",
            "cmd": ["sudo", "systemctl", "restart", "sddm"],
            "user_env": False, "detached": False,
        }
        order.append("restart-session")
    if have_kodi:
        actions["stop-kodi"] = {
            "label": "Stop Kodi",
            "description": "Stop the Kodi flatpak; relaunch it from Game Mode",
            "danger": "medium",
            "cmd": ["flatpak", "kill", "tv.kodi.Kodi"],
            "user_env": True, "detached": False,
        }
        order.append("stop-kodi")
    actions["reboot"] = {"label": "Reboot", "description": "Reboot the box", "danger": "high",
                         "cmd": ["sudo", "systemctl", "reboot"], "user_env": False, "detached": True}
    actions["poweroff"] = {"label": "Power Off", "description": "Power off the box", "danger": "high",
                           "cmd": ["sudo", "systemctl", "poweroff"], "user_env": False, "detached": True}
    order += ["reboot", "poweroff"]
    return {"units": units, "actions": actions, "action_order": order}


def _plugin_version() -> str:
    """This plugin's own version, from its package.json. "0" when unreadable
    (compares older than any real tag, so an unreadable state can update)."""
    try:
        with open(os.path.join(_plugin_dir(), "package.json")) as f:
            return str(json.load(f).get("version") or "0")
    except Exception:
        return "0"


def _update_ssl_context():
    for path in _SYSTEM_CA_BUNDLES:
        try:
            return ssl.create_default_context(cafile=path)
        except OSError:  # Includes ssl.SSLError for malformed bundles.
            continue
    return ssl.create_default_context()


def _http_get(url, out_path=None):
    """GET url with a UA (GitHub API requires one) and a hard timeout.
    With out_path: stream to that file, enforcing UPDATE_MAX_BYTES, return the
    byte count. Without: return the decoded JSON body."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "couchside-decky-selfupdate",
        "Accept": "application/octet-stream" if out_path else "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=UPDATE_TIMEOUT_S,
                                context=_update_ssl_context()) as r:
        if out_path is None:
            return json.loads(r.read(UPDATE_MAX_BYTES).decode())
        total = 0
        with open(out_path, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    return total
                total += len(chunk)
                if total > UPDATE_MAX_BYTES:
                    raise ValueError(f"download exceeds {UPDATE_MAX_BYTES} bytes: {url}")
                f.write(chunk)


def _fetch_latest_release():
    """Latest release descriptor: (version, {asset_name: download_url}).
    Raises on network/shape errors."""
    rel = _http_get(RELEASE_API)
    tag = str(rel.get("tag_name") or "")
    version = tag.lstrip("v")
    if not version:
        raise ValueError("release has no tag_name")
    assets = {}
    for a in rel.get("assets") or []:
        name, url = a.get("name"), a.get("browser_download_url")
        if name and url:
            assets[name] = url
    return version, assets


def _verify_sums(staging, sums, sig):
    pub = os.path.join(staging, "release-pub.pem")
    for key in (RELEASE_PUBKEY_PEM, RELEASE_PUBKEY_PEM_BACKUP):
        with open(pub, "w") as f:
            f.write(key)
        p = _run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", pub,
                  "-rawin", "-in", str(sums), "-sigfile", str(sig)])
        if p.returncode == 0:
            return key.encode()
    raise ValueError("release signature verification FAILED")


def _verify_release(staging, tarball, sums, sig):
    """Check the signature before trusting the tarball hash."""
    _verify_sums(staging, sums, sig)
    # (2) tarball hash against the now-trusted SHA256SUMS
    h = hashlib.sha256()
    with open(tarball, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    digest = h.hexdigest()
    want = None
    with open(sums) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lstrip("*") == "Couchside.tar.gz":
                want = parts[0].lower()
    if not want:
        raise ValueError("SHA256SUMS has no entry for Couchside.tar.gz")
    if digest != want:
        raise ValueError(f"tarball sha256 mismatch: got {digest}, signed {want}")


def _extract_tarball(tarball, dest):
    """Extract to dest with the stdlib 'data' filter (blocks abs paths, ..,
    links out of tree, setuid — everything a hostile tar could try). Falls back
    to a manual member check on Pythons without extraction filters."""
    with tarfile.open(tarball) as t:
        try:
            t.extractall(dest, filter="data")
        except TypeError:  # < 3.12: no filter kwarg
            base = os.path.realpath(dest)
            for m in t.getmembers():
                p = os.path.realpath(os.path.join(dest, m.name))
                if not p.startswith(base + os.sep):
                    raise ValueError(f"tar member escapes destination: {m.name}")
                if m.islnk() or m.issym():
                    raise ValueError(f"tar member is a link: {m.name}")
            t.extractall(dest)


def _theme_document_validate(value):
    if value is None:
        return None
    keys = {"format", "version", "name", "author", "layout", "accent", "wallpaper", "motion", "stats"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("unknown or missing theme document fields")
    if value["format"] != "couchside-theme" or type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("unsupported theme document")
    for key, limit in (("name", 60), ("author", 80)):
        text = value[key]
        if not isinstance(text, str) or len(text) > limit or any(ord(c) < 32 or ord(c) == 127 for c in text):
            raise ValueError("invalid theme metadata")
    if not value["name"].strip():
        raise ValueError("theme name required")
    if any(not isinstance(value[k], str) for k in ("layout", "accent", "wallpaper")):
        raise ValueError("invalid theme option type")
    if value["layout"] not in ("couchside", "orbit", "shelf", "wave", "channels", "crossbar", "horizon") or value["accent"] not in ("teal", "blue", "violet", "amber") or value["wallpaper"] not in ("original", "midnight", "ocean", "forest", "sunset"):
        raise ValueError("unknown theme option")
    if type(value["motion"]) is not bool or type(value["stats"]) is not bool:
        raise ValueError("invalid theme flag")
    return dict(value, name=value["name"].strip(), author=value["author"].strip())


class Plugin:
    # ---- lifecycle -------------------------------------------------------
    async def _main(self):
        # _target_user() now RAISES rather than guess on an ambiguous box, so keep
        # it out of the load path — a log line must never fail the plugin load.
        try:
            who = _target_user()
        except Exception as e:
            who = f"<unresolved: {e}>"
        log.info("Couchside plugin loaded (target user: %s)", who)
        # Reconcile the running service with this (possibly just-updated) plugin
        # bundle, and take over install.sh's dormant unit. Best-effort: never let
        # a reconcile error fail the plugin load.
        try:
            self._arm_on_load()
        except Exception:
            log.exception("Couchside on-load reconcile failed")

    async def _unload(self):
        log.info("Couchside plugin unloaded")

    def _arm_on_load(self):
        """Load-time reconciliation so the plugin OWNS the service with no manual
        click. Two idempotent, best-effort jobs:

          1. Propagate a bundle refresh. Decky replaces this plugin dir on update
             (self_update or the store) and reloads us, but never calls install().
             If the vendored service is newer than the copy on disk, install it +
             restart, so a plugin update becomes a service update automatically —
             no Re-install click, no box stuck on an old service.
          2. Take over install.sh's dormant unit. When Decky is present the box
             installer leaves couchside.service installed-but-disabled and hands
             it to us; enable + start it here so the handoff needs no user action.

        Only touches an ALREADY-installed unit (UNIT_DST present): a first-time
        install still goes through the explicit Install button / _do_install.
        Reconcile existing restart grants, but never create grants on a box
        without a managed policy. Same no-downgrade rule — never replace a strictly
        newer installed service with an older vendored one.
        """
        if not os.path.exists(UNIT_DST):
            return  # nothing installed yet; leave first install to the button
        pdir = _plugin_dir()
        src_daemon = os.path.join(pdir, "defaults", "couchsided.py")
        if not os.path.isfile(src_daemon):
            return
        changed = False
        # Repair missing companions even when install.sh installed this same
        # agent already. Restart once for either change, including a repair
        # of the helpers. Leave a busy or privately provisioned box alone.
        try:
            pw = pwd.getpwnam(_target_user())
            changed = _install_agent(pdir, pw, manual=False)
        except Exception:
            log.exception("couchside: on-load service refresh deferred")
            return
        if changed:
            try:
                _install_saber_sounds(pdir, pw)
            except Exception:
                log.exception("couchside: audio defaults refresh deferred")
        # (1b) repair the config path on boxes installed by a pre-fix plugin.
        # Those got config.json root-owned in ETC_DIR and a unit with no
        # --config, so the agent silently could not save anything (every TV
        # pairing 500'd). A plugin update alone must fix them: users do not know
        # to click Re-install, and the symptom looks like a broken app, not a
        # broken install.
        #
        # The unit is rewritten ONLY when it lacks --config. That is what makes
        # this safe next to install.sh: install.sh's unit already passes
        # --config, so it is left completely alone on a dual-install box.
        try:
            pw = pwd.getpwnam(_target_user())
            # Recomputed rather than reused from step (1): that block is wrapped
            # in its own try/except, so an early failure there would leave the
            # name unbound and silently skip this repair.
            daemon_path = os.path.join(pw.pw_dir, ".local", "opt", "couchside",
                                       "couchsided.py")
            if _migrate_legacy_config(pw.pw_uid, pw.pw_gid):
                changed = True
            with open(UNIT_DST) as f:
                live_unit = f.read()
            if not _execstart_has_config(live_unit):
                if os.path.isfile(os.path.join(pdir, "defaults", "couchside.service")):
                    unit = _render_unit(pw.pw_name, pw.pw_uid, daemon_path)
                    with open(UNIT_DST, "w") as f:
                        f.write(unit)
                    os.chmod(UNIT_DST, 0o644)
                    os.chown(UNIT_DST, 0, 0)
                    _run(["systemctl", "daemon-reload"], check=True)
                    log.info("couchside: repaired unit to pass --config %s",
                             CONFIG_FILE)
                    changed = True
        except Exception:
            log.exception("couchside: on-load config-path repair skipped")
        # (1c) upgrade only an existing managed policy, even if the plugin
        # bundle and installed agent already have the same version.
        try:
            if _reconcile_sudoers():
                changed = True
        except Exception:
            log.exception("couchside: on-load sudoers grant repair skipped")
        # (2) arm the unit: enable if install.sh left it dormant, (re)start if we
        # swapped the binary or it isn't running.
        try:
            enabled = _run(["systemctl", "is-enabled", "--quiet", "couchside.service"]).returncode == 0
            active = _run(["systemctl", "is-active", "--quiet", "couchside.service"]).returncode == 0
            if not enabled:
                _run(["systemctl", "enable", "couchside.service"])
            if changed or not active:
                _run(["systemctl", "restart", "couchside.service"])
        except Exception:
            log.exception("couchside: on-load service arm skipped")

    # ---- install / upgrade ----------------------------------------------
    async def install(self):
        try:
            self._do_install()
            return {"ok": True}
        except Exception as e:
            log.exception("Couchside install failed")
            return {"ok": False, "error": str(e)}

    def _do_install(self):
        user = _target_user()
        pw = pwd.getpwnam(user)
        uid, gid, home = pw.pw_uid, pw.pw_gid, pw.pw_dir
        pdir = _plugin_dir()
        src_daemon = os.path.join(pdir, "defaults", "couchsided.py")
        src_unit = os.path.join(pdir, "defaults", "couchside.service")
        for f in (src_daemon, src_unit):
            if not os.path.isfile(f):
                raise FileNotFoundError(f"bundled service file missing: {f}")

        # (c) Install the reviewed, bundled daemon and optional setup files
        # as the desktop user. Never chown the entire tree (saved pairings,
        # active runtime, cached downloads) or follow links in it as root.
        dst_daemon = os.path.join(home, ".local", "opt", "couchside", "couchsided.py")
        _install_agent(pdir, pw, manual=True)
        _install_saber_sounds(pdir, pw)

        # (d) token: canonical /etc/couchside/token, restored from the agent's
        # mirror if an OS update dropped it (see _ensure_token), mirror refreshed.
        token = _ensure_token(uid, gid)

        # (e) config.json in the user-owned state dir, migrating any legacy copy.
        # Migration must run BEFORE the "only if absent" check, or a box that
        # already has TV pairings in the legacy path would get a fresh default
        # config and appear to have lost them.
        _migrate_legacy_config(uid, gid)
        if not (os.path.exists(CONFIG_FILE) and os.path.getsize(CONFIG_FILE) > 0):
            have_sddm = _run(["systemctl", "cat", "sddm.service"]).returncode == 0
            # Per-user flatpaks are invisible to root, so probe as the DESKTOP USER
            # (matches install.sh, which runs `flatpak info` as the invoking user).
            have_kodi = (shutil.which("flatpak") is not None
                         and _run(["sudo", "-u", user, "flatpak", "info", "tv.kodi.Kodi"]).returncode == 0)
            # User-owned 0600, matching install.sh: the agent runs as this user
            # and MUST be able to rewrite the file when a pairing is saved.
            # Written via _write_private, NOT open(..., "w"): os.path.exists() is
            # False for a DANGLING symlink, and root following one would create
            # an arbitrary file and then chown it to the user.
            _write_private(CONFIG_FILE,
                           json.dumps(_gen_config(have_sddm, have_kodi), indent=2),
                           uid, gid)

        # (f0) Fixed-arg journal wrapper the sudoers rule grants. Root-owned
        # (0755) in the root-owned ETC_DIR so the desktop user can execute but
        # never modify it (a modifiable target would be root-code injection).
        with open(JOURNAL_WRAPPER, "w") as f:
            f.write(_JOURNAL_WRAPPER_SRC)
        os.chmod(JOURNAL_WRAPPER, 0o755)
        os.chown(JOURNAL_WRAPPER, 0, 0)

        # (f) use the same validated policy as the upgrade path.
        _reconcile_sudoers(install_user=user)

        # (f2) /dev/uinput access for the virtual gamepad
        os.makedirs("/etc/udev/rules.d", exist_ok=True)
        with open(UINPUT_UDEV, "w") as f:
            f.write('KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", '
                    'OPTIONS+="static_node=uinput"\n')
        with open(UINPUT_MODLOAD, "w") as f:
            f.write("uinput\n")
        _run(["modprobe", "uinput"])
        _run(["usermod", "-aG", "input", user])
        _run(["udevadm", "control", "--reload-rules"])
        _run(["udevadm", "trigger", "--name-match=uinput"])

        # (f3) /dev/rtc0 access for scheduled wake (RTC alarm). The service is already
        # in group 'input' (added above), so this grant needs no sudoers change.
        with open(RTC_UDEV, "w") as f:
            f.write('KERNEL=="rtc0", SUBSYSTEM=="rtc", GROUP="input", MODE="0660"\n')
        _run(["udevadm", "control", "--reload-rules"])
        _run(["udevadm", "trigger", "--subsystem-match=rtc", "--action=change"])

        # (g) systemd unit, rendered from the template install.sh owns
        unit = _render_unit(user, uid, dst_daemon)
        with open(UNIT_DST, "w") as f:
            f.write(unit)
        os.chmod(UNIT_DST, 0o644)
        os.chown(UNIT_DST, 0, 0)
        _run(["systemctl", "daemon-reload"], check=True)
        _run(["systemctl", "enable", "couchside.service"], check=True)
        _run(["systemctl", "restart", "couchside.service"], check=True)

        # (h) firewall (Bazzite/Fedora has firewalld; SteamOS usually none)
        if shutil.which("firewall-cmd") and _run(["firewall-cmd", "--state"]).returncode == 0:
            port = _read_port()
            _run(["firewall-cmd", f"--add-port={port}/tcp", "--permanent"])
            _run(["firewall-cmd", "--reload"])

        # (i) retire pre-rename installs so they don't fight for the port/uinput
        for old_etc, old_unit, old_sudoers in OLD_INSTALLS:
            unit_path = f"/etc/systemd/system/{old_unit}"
            if os.path.exists(unit_path):
                _run(["systemctl", "disable", "--now", old_unit])
                try:
                    os.remove(unit_path)
                except OSError:
                    pass
                _run(["systemctl", "daemon-reload"])
            if os.path.exists(old_sudoers):
                try:
                    os.remove(old_sudoers)
                except OSError:
                    pass

    # ---- status ----------------------------------------------------------
    async def status(self):
        installed = os.path.exists(UNIT_DST)
        running = _run(["systemctl", "is-active", "--quiet", "couchside.service"]).returncode == 0
        port = _read_port()
        version = None
        if running:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
                    version = json.loads(r.read().decode()).get("version")
            except Exception:
                pass
        health = _controller_health(port, running)
        return {"installed": installed, "running": running, "port": port,
                "agent_version": version, "uinput_ready": health["state"] == "accessible",
                "controller_health": health}

    # ---- pairing (for the QR) -------------------------------------------
    async def report_theme_ui(self, state, detail=""):
        if state not in ("rendered", "error", "hook") or not isinstance(detail, str):
            return False
        detail = detail[:160].replace("\n", " ").replace("\r", " ")
        log.info("Couchside themes UI: %s %s", state, detail)
        self._theme_ui = {"state": state, "detail": detail}
        return True

    async def set_steam_theme(self, patch):
        """TV controls use the same authenticated agent validation as the phone.

        Never accept URLs, paths, code, install flags or raw settings files.
        Keep credentials inside the backend and bound the response and timeout.
        """
        if not isinstance(patch, dict) or not patch or set(patch) - {"enabled", "theme", "accent", "motion"}:
            return {"ok": False, "error": "Invalid theme settings"}
        for key in ("enabled", "motion"):
            if key in patch and type(patch[key]) is not bool:
                return {"ok": False, "error": "Invalid theme flag"}
        for key, allowed in (("theme", ("couchside", "orbit", "shelf", "wave", "channels", "crossbar", "horizon")),
                             ("accent", ("teal", "blue", "violet", "amber"))):
            if key in patch and (not isinstance(patch[key], str) or patch[key] not in allowed):
                return {"ok": False, "error": "Unknown " + key}
        def save():
            token = _read_token(TOKEN_FILE) or _read_token(_token_mirror(), strict=True)
            if not token:
                return {"ok": False, "error": "Pair Couchside with the local service first"}
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/steam/themes" % _read_port(),
                data=json.dumps(patch).encode("utf-8"), method="POST",
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=4) as response:
                    raw = response.read(16385)
                if len(raw) > 16384:
                    raise ValueError("Theme response too large")
                return {"ok": True, "state": json.loads(raw)}
            except urllib.error.HTTPError as error:
                try:
                    body = json.loads(error.read(4096))
                    detail = str(body.get("error", "Theme settings were refused"))[:180]
                except (ValueError, OSError):
                    detail = "Theme settings were refused"
                return {"ok": False, "error": detail}
            except (OSError, ValueError):
                return {"ok": False, "error": "Couchside service unavailable. Your saved theme is unchanged."}
        return await asyncio.to_thread(save)

    async def open_virtual_controller(self):
        # A panel remount or second tap must not issue another Steam add request.
        job = getattr(self, "_controller_setup", None)
        if job is not None and not job.done():
            return {"ok": False, "error": "Virtual Controller setup is already running."}
        self._controller_setup = asyncio.create_task(asyncio.to_thread(_open_virtual_controller))
        return await asyncio.shield(self._controller_setup)

    async def get_theme_game_stats(self, appid):
        # Fixed loopback route. Tokens and Steam API keys never reach the renderer.
        if type(appid) is not int or not 0 < appid < 10000000000:
            return {}
        def read():
            token = _read_token(TOKEN_FILE) or _read_token(_token_mirror(), strict=True)
            if not token:
                return {}
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/steam/themes/game?appid=%d" % (_read_port(), appid),
                headers={"Authorization": "Bearer " + token})
            try:
                with urllib.request.urlopen(req, timeout=3) as response:
                    raw = response.read(4097)
                value = json.loads(raw) if len(raw) <= 4096 else {}
                if not isinstance(value, dict) or value.get("appid") != appid:
                    return {}
                return {k: value[k] for k in ("appid", "configured", "hours", "last_played", "achievements") if k in value}
            except (OSError, ValueError):
                return {}
        # Single-flight backend work caps threads even if the UI is reopened.
        task = getattr(self, "_theme_stats_task", None)
        if task is not None and not task.done():
            return {}
        task = asyncio.create_task(asyncio.to_thread(read))
        self._theme_stats_task = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=3.5)
        except asyncio.TimeoutError:
            return {}

    async def get_steam_theme(self):
        # One worker at a time: a slow external library must not block Decky's
        # event loop or accumulate a new scanning thread on every phone poll.
        task = getattr(self, "_steam_theme_task", None)
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(self._steam_theme_snapshot))
            self._steam_theme_task = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=2)
        except (asyncio.TimeoutError, OSError, ValueError):
            return {"settings": {"version": 1, "installed": False, "enabled": False,
                                 "theme": "couchside", "accent": "teal", "motion": False},
                    "games": []}

    @staticmethod
    def _theme_runtime(name):
        return bool(re.match(r"^(?:Proton(?: \d| -| Experimental$| Hotfix$)|Steam Linux Runtime(?: |$)|Steamworks Common Redistributables$|Steamworks Shared$)", name, re.I))

    def _steam_theme_snapshot(self):
        """Read data for the optional renderer; malformed settings restore Steam.

        No theme executes Python/JS or supplies paths. This root backend only
        reads bounded regular files and never writes into a user-owned directory.
        """
        defaults = {"version": 1, "installed": False, "enabled": False,
                    "theme": "couchside", "accent": "teal", "motion": True, "studio": None}
        revision = ""
        theme_path = os.path.join(STATE_DIR, "steam-themes.json")
        def read_regular(path, limit):
            nonlocal revision
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK |
                         getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("not a regular file")
                if path == theme_path:
                    revision = str(info.st_mtime_ns)
                text = f.read(limit + 1)
            if len(text) > limit:
                raise ValueError("file too large")
            return text
        try:
            data = json.loads(read_regular(theme_path, 4096))
            if not isinstance(data, dict) or set(data) - set(defaults):
                raise ValueError("invalid schema")
            data = dict(defaults, **data)
            data["studio"] = _theme_document_validate(data["studio"])
            if data["studio"] and any(data[k] != data["studio"][v] for k, v in (("theme", "layout"), ("accent", "accent"), ("motion", "motion"))):
                raise ValueError("theme document mismatch")
            if type(data["version"]) is not int or data["version"] != 1:
                raise ValueError("invalid version")
            for key in ("installed", "enabled", "motion"):
                if type(data[key]) is not bool:
                    raise ValueError("invalid flag")
            if data["theme"] not in ("couchside", "orbit", "shelf", "wave", "channels", "crossbar", "horizon") or data["accent"] not in ("teal", "blue", "violet", "amber"):
                raise ValueError("invalid theme")
            if not data["installed"]:
                data["enabled"] = False
        except (OSError, ValueError, TypeError):
            data = defaults
        if not data["enabled"]:
            return {"settings": data, "games": [], "revision": revision}
        cached = getattr(self, "_theme_games_cache", (0, []))
        if time.monotonic() - cached[0] > 60:
            games = []
            try:
                home = pwd.getpwnam(_target_user()).pw_dir
                roots = [os.path.join(home, ".local/share/Steam"),
                         os.path.join(home, ".steam/steam")]
                root = next(r for r in roots if os.path.isdir(os.path.join(r, "steamapps")))
                libraries = [os.path.join(root, "steamapps")]
                try:
                    vdf = read_regular(os.path.join(root, "steamapps/libraryfolders.vdf"), 131072)
                    libraries.extend(os.path.join(path, "steamapps") for path in
                                     re.findall(r'"path"\s+"([^"\n]+)"', vdf)[:32])
                except (OSError, ValueError):
                    pass
                seen = set()
                budget = 1024
                for library in dict.fromkeys(map(os.path.realpath, libraries)):
                    try:
                        with os.scandir(library) as entries:
                            for entry in entries:
                                budget -= 1
                                if budget < 0:
                                    break
                                if not re.fullmatch(r"appmanifest_[0-9]{1,10}\.acf", entry.name):
                                    continue
                                try:
                                    text = read_regular(entry.path, 65536)
                                    appid = int(re.search(r'"appid"\s+"([0-9]+)"', text)[1])
                                    name = re.search(r'"name"\s+"([^"\n]+)"', text)[1][:160]
                                    if 0 < appid < 2**32 and appid not in seen and not self._theme_runtime(name):
                                        seen.add(appid)
                                        games.append({"appid": appid, "name": name})
                                except (OSError, ValueError, TypeError):
                                    continue
                    except OSError:
                        continue
                    if budget < 0:
                        break
                games.sort(key=lambda g: g["name"].casefold())
            except (OSError, StopIteration, KeyError):
                pass
            cached = (time.monotonic(), games[:120])
            self._theme_games_cache = cached
        return {"settings": data, "games": cached[1], "revision": revision,
                "ui": getattr(self, "_theme_ui", None)}

    async def get_pairing(self):
        # Canonical first, then the agent's mirror (agent >= 2.9.114): when an OS
        # update dropped /etc/couchside/token, the mirror is exactly what the agent
        # is serving, and without this fallback the QR would be dead precisely
        # when the box needs re-showing it.
        token = _read_token(TOKEN_FILE) or _read_token(_token_mirror(), strict=True)
        if not token:
            return {"ok": False, "error": "not installed yet"}
        port = _read_port()
        host = f"{_hostname_short()}.local"
        # HTTPS relaunch link; token rides the #fragment so it never hits the web server.
        pair_url = f"https://couchside.tv/pair#host={host}&port={port}&token={token}"
        # Ship the raw LAN IP too: the .local host is mDNS and may not resolve
        # where mDNS is blocked, so the phone can fall back to &ip=. Keep both.
        ip = _lan_ip()
        if ip:
            pair_url += f"&ip={ip}"
        return {"ok": True, "host": host, "port": port, "token": token, "pair_url": pair_url}

    # ---- actions ---------------------------------------------------------
    async def restart_agent(self):
        p = _run(["systemctl", "restart", "couchside.service"])
        return {"ok": p.returncode == 0, "error": p.stderr.strip() or None}

    async def regenerate_token(self):
        try:
            # The token's owner must be the account the SERVICE runs as, or the
            # agent cannot read it. Take it from the unit's User= first; seat
            # detection is only a fallback (a box at a login screen reported its
            # greeter account there, and the agent then read neither file).
            user = _service_user() or _target_user()
            pw = pwd.getpwnam(user)
            token = secrets.token_hex(24)
            os.makedirs(ETC_DIR, exist_ok=True)
            # Canonical first: this write IS the revocation (the agent reads
            # /etc/couchside/token before its mirror). Then the mirror, so both
            # copies agree even if the restart below fails; the agent would also
            # re-sync it from the canonical file on its next start.
            _write_private(TOKEN_FILE, token + "\n", pw.pw_uid, pw.pw_gid)
            _sync_token_mirror(token, pw.pw_uid, pw.pw_gid)
            _run(["systemctl", "restart", "couchside.service"])
            return {"ok": True, "token": token}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def uninstall(self, purge=False):
        try:
            user = _target_user()
            home = pwd.getpwnam(user).pw_dir
            _run(["systemctl", "disable", "--now", "couchside.service"])
            for p in (UNIT_DST, UINPUT_UDEV, UINPUT_MODLOAD, RTC_UDEV, JOURNAL_WRAPPER):
                if os.path.exists(p):
                    os.remove(p)
            _run(["systemctl", "daemon-reload"])
            shutil.rmtree(os.path.join(home, ".local", "opt", "couchside"), ignore_errors=True)

            # Mirror the install's system-level side effects so an uninstall
            # leaves nothing behind. All best-effort / idempotent: a missing
            # file or a tool that isn't present must never abort the uninstall.
            # (a) firewalld port we opened
            if shutil.which("firewall-cmd") and _run(["firewall-cmd", "--state"]).returncode == 0:
                port = _read_port()
                _run(["firewall-cmd", f"--remove-port={port}/tcp", "--permanent"])
                _run(["firewall-cmd", "--reload"])
            # (b) Wake-on-LAN .link, if the box installer armed one
            if os.path.exists(WOL_LINK):
                try:
                    os.remove(WOL_LINK)
                except OSError:
                    pass
            # (c) drop the service user from the 'input' group we added it to
            if shutil.which("gpasswd"):
                _run(["gpasswd", "-d", user, "input"])
            elif shutil.which("usermod"):
                # rebuild the supplementary list without 'input'
                try:
                    import grp
                    keep = [g.gr_name for g in grp.getgrall()
                            if user in g.gr_mem and g.gr_name != "input"]
                    _run(["usermod", "-G", ",".join(keep), user])
                except Exception:
                    pass

            # Retire any pre-rename installs (rescue-agent / couchpilot) too, so a
            # purge is a clean slate. Units always; sudoers only on purge, matching
            # the current-install sudoers being purge-gated below.
            for old_etc, old_unit, old_sudoers in OLD_INSTALLS:
                unit_path = f"/etc/systemd/system/{old_unit}"
                if os.path.exists(unit_path):
                    _run(["systemctl", "disable", "--now", old_unit])
                    try:
                        os.remove(unit_path)
                    except OSError:
                        pass
                    _run(["systemctl", "daemon-reload"])
                if purge:
                    shutil.rmtree(old_etc, ignore_errors=True)
                    if os.path.exists(old_sudoers):
                        try:
                            os.remove(old_sudoers)
                        except OSError:
                            pass

            if purge:
                shutil.rmtree(ETC_DIR, ignore_errors=True)
                # config.json moved here, so a purge that skipped it would leave
                # the box's pairings behind and a reinstall would silently adopt
                # them — surprising for someone who asked to purge.
                shutil.rmtree(STATE_DIR, ignore_errors=True)
                for f in (SUDOERS_FILE, SUDOERS_FILE_LEGACY):
                    if os.path.exists(f):
                        os.remove(f)
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ---- self-update ------------------------------------------------------
    async def check_update(self):
        """Compare this plugin's version against the latest GitHub release.
        Read-only: no downloads beyond the release metadata."""
        current = _plugin_version()
        try:
            latest, _assets = _fetch_latest_release()
            return {"ok": True, "current": current, "latest": latest,
                    "update_available": _ver_gt(latest, current)}
        except Exception as e:
            log.warning("couchside: update check failed: %s", e)
            return {"ok": False, "current": current, "update_available": False,
                    "error": str(e)}

    async def self_update(self):
        """Replace this plugin (and its vendored service) with the latest GitHub
        release, IF it is strictly newer and its signature verifies. On success
        a detached `systemctl restart plugin_loader` fires ~2s later so the
        reply reaches the UI before Decky reloads."""
        try:
            current = _plugin_version()
            latest, assets = _fetch_latest_release()
            if not _ver_gt(latest, current):
                return {"ok": True, "updated": False, "version": current}

            need = ("Couchside.tar.gz", "SHA256SUMS", "SHA256SUMS.sig")
            missing = [n for n in need if n not in assets]
            if missing:
                # No sig => no update. Root code refuses unsigned releases.
                raise ValueError("release v%s is missing asset(s): %s"
                                 % (latest, ", ".join(missing)))

            staging = tempfile.mkdtemp(prefix="couchside-update-")
            try:
                paths = {}
                for n in need:
                    paths[n] = os.path.join(staging, n)
                    _http_get(assets[n], out_path=paths[n])
                _verify_release(staging, paths["Couchside.tar.gz"],
                                paths["SHA256SUMS"], paths["SHA256SUMS.sig"])

                newroot = os.path.join(staging, "x")
                _extract_tarball(paths["Couchside.tar.gz"], newroot)
                newdir = os.path.join(newroot, "Couchside")
                # Sanity: shipped tree is what the tag says it is, and compiles.
                with open(os.path.join(newdir, "package.json")) as f:
                    shipped = str(json.load(f).get("version") or "")
                if shipped != latest:
                    raise ValueError(f"tarball version {shipped!r} != release v{latest}")
                _run(["python3", "-m", "py_compile",
                      os.path.join(newdir, "main.py"),
                      os.path.join(newdir, "defaults", "agent_refresh.py"),
                      os.path.join(newdir, "defaults", "couchsided.py")], check=True)

                _verified_agent(Path(newdir) / "defaults")

                # Swap: current dir -> backup (kept for manual rollback until
                # the next update), verified new tree in, root-owned throughout —
                # Decky silently skips plugins that are not root-owned. The
                # backup must live OUTSIDE the plugins dir: Decky loads every
                # plugin.json-bearing folder in there, and a Couchside.bak
                # would come up as a duplicate plugin.
                pdir = _plugin_dir()
                bak = os.path.join(os.path.dirname(os.path.dirname(pdir)),
                                   "couchside-plugin.bak")
                shutil.rmtree(bak, ignore_errors=True)
                os.rename(pdir, bak)
                try:
                    shutil.move(newdir, pdir)
                    _chown(pdir, 0, 0, recursive=True)
                except Exception:
                    shutil.rmtree(pdir, ignore_errors=True)
                    os.rename(bak, pdir)  # roll back to the working install
                    raise
            finally:
                shutil.rmtree(staging, ignore_errors=True)

            log.info("couchside: self-updated %s -> %s; restarting plugin_loader",
                     current, latest)
            # Detached + delayed so this reply lands before the loader (and this
            # process) restarts. Same LD_LIBRARY_PATH fix as _run: systemctl
            # must load the OS libcrypto, not Decky's bundled one.
            env = dict(os.environ)
            orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
            if orig is not None:
                env["LD_LIBRARY_PATH"] = orig
            else:
                env.pop("LD_LIBRARY_PATH", None)
            subprocess.Popen(["/bin/sh", "-c",
                              "sleep 2; systemctl restart plugin_loader"],
                             env=env, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "updated": True, "version": latest}
        except Exception as e:
            log.exception("Couchside self-update failed")
            return {"ok": False, "error": str(e)}
