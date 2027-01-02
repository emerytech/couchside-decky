"""Fixed Decky installer worker. Runs only as the desktop user, never as root.

The parent verifies the bundled sources before passing bytes over stdin.
No downloads, activation, payload extraction, or execution of agent code.
"""
import base64
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

DAEMON = "couchsided.py"
MENU = "controller_menu.py"
HELPERS = ("portal_shortcut.py", "portal_display.py", "portal_addon.py")
CATALOG = "portal-release.json"
PORTAL = (*HELPERS, CATALOG)
SAVER = "couchside-screensaver.sh"
GRID = tuple(f"steam-grid/screensaver-{size}.png" for size in ("landscape", "portrait", "logo"))
BUSY, PRIVATE, UPDATED = 3, 4, 10


def check(ok):
    if not ok:
        raise ValueError("Unsafe or incompatible agent installation")


def directory(path, create=False):
    if create:
        path.mkdir(exist_ok=True, mode=0o700)
    info = path.lstat()
    check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and not info.st_mode & 0o022)


def regular(info):
    check(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
          and info.st_nlink == 1 and not info.st_mode & 0o022)


def current(path):
    if not os.path.lexists(path):
        return None
    regular(path.lstat())
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        info = os.fstat(src.fileno())
        regular(info)
        check(info.st_size <= 16 << 20)
        return src.read(), stat.S_IMODE(info.st_mode)


def lock(stack, path):
    if os.path.lexists(path):
        regular(path.lstat())
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stack.enter_context(os.fdopen(fd, "r+b"))
    regular(os.fstat(fd))
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def session_open():
    for args in (("-Htn", "state", "established",
                  "( sport = :19781 or dport = :19781 or sport = :19782 or dport = :19782 )"),
                 ("-Hltn", "sport = :19778")):
        # A missing or failed probe must not be mistaken for an idle receiver.
        if subprocess.check_output(["/usr/bin/ss", *args], timeout=3).strip():
            return True
    return False


def version(data):
    rows = re.findall(rb"^VERSION\b.*$", data, re.M)
    check(len(rows) == 1)
    match = re.fullmatch(rb'VERSION *= *"([0-9]+\.[0-9]+\.[0-9]+)"', rows[0])
    check(match)
    return tuple(map(int, match[1].split(b".")))


def portable(data):
    rows = re.findall(rb"^PINNED\b.*$", data, re.M)
    return len(rows) == 1 and re.fullmatch(rb"PINNED = \{\}(?:[ \t]+#.*)?", rows[0])


def catalog(data):
    check(len(data) <= 2048 and data.lstrip().startswith(b"{"))
    pairs = json.loads(data, object_pairs_hook=list)
    meta = dict(pairs)
    check(len(pairs) == 6 and set(meta) == {"archive", "key", "manifest", "portable", "size", "version"})
    check(meta["portable"] is True and type(meta["size"]) is int and 0 < meta["size"] <= 256 << 20)
    check(all(re.fullmatch("[0-9a-f]{64}", meta[k]) for k in ("archive", "key", "manifest")))
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)-beta\.([0-9]+)", meta["version"])
    check(match)
    return tuple(map(int, match.groups()))


def publish(base, files, previous):
    """Stage beside the destination. Withdraw the catalog while swapping
    helpers. Installed Portal fails closed without it. Publish it last, or
    restore the entire previous set on any ordinary write/rename error.
    """
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        staging = Path(tmp)
        for n, (data, mode) in enumerate(files.values()):
            target = staging / str(n)
            target.write_bytes(data)
            target.chmod(mode)
        old_catalog = staging / "catalog"
        swapped = []
        try:
            if CATALOG in files and previous[CATALOG] is not None:
                (base/CATALOG).replace(old_catalog)
            for n, name in enumerate(files):
                old = staging / (str(n) + ".old")
                path = base / name
                if previous[name] is not None and name != CATALOG:
                    data, mode = previous[name]
                    old.write_bytes(data)
                    old.chmod(mode)
                (staging/str(n)).replace(path)
                swapped.append((path, old))
        except BaseException:
            for path, old in reversed(swapped):
                if old.exists():
                    old.replace(path)
                else:
                    path.unlink()
            if old_catalog.exists():
                old_catalog.replace(base/CATALOG)
            raise


def install(home, files, manual):
    check(os.getuid() == os.geteuid() != 0)
    check(set(files) <= {DAEMON, MENU, *PORTAL, SAVER, *GRID})
    incoming = version(files[DAEMON])
    compile(files[DAEMON], DAEMON, "exec")
    check((MENU in files) == (incoming >= (2, 9, 154)))
    if MENU in files:
        check(0 < len(files[MENU]) <= 1 << 20)
        compile(files[MENU], MENU, "exec")
    companion = bool(set(files).intersection(PORTAL))
    if companion:
        check(set(PORTAL) <= set(files) and portable(files["portal_addon.py"]))
        release = catalog(files[CATALOG])
        for name in HELPERS:
            compile(files[name], name, "exec")
    base = home / ".local/opt/couchside"
    for folder in (home/".local", home/".local/opt", base):
        directory(folder, create=True)

    with contextlib.ExitStack() as stack:
        # Serialize Decky installs without leaving a lock file inside a
        # privately managed installation.
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = current(base/DAEMON)
        if before and version(before[0]) > incoming:
            if manual:
                raise ValueError("Installed service is newer")
            return 0
        if before and version(before[0]) == incoming and before[0] != files[DAEMON]:
            raise ValueError("Unversioned service change")
        root = base/"portal-beta"
        live = root/"installed"
        addon = current(base/"portal_addon.py")
        if addon and not portable(addon[0]):
            return PRIVATE
        if companion or os.path.lexists(root):
            directory(root, create=True)
            check(stat.S_IMODE(root.lstat().st_mode) == 0o700)
            lock(stack, root/"addon.lock")
            if os.path.lexists(root/"handheld"):
                return BUSY
            if os.path.lexists(live):
                directory(live)
                if os.path.lexists(live/"controller.pin"):
                    return PRIVATE
                lock(stack, live/"launcher.lock")
                if session_open():
                    return BUSY
        # Read again under the installer's add-on lock, including the
        # registration check in case another installer just finished.
        previous = {name: current(base/name) for name in PORTAL}
        addon = previous["portal_addon.py"]
        if addon and not portable(addon[0]):
            return PRIVATE
        if not companion:
            check(not any(previous.values()))
        elif previous[CATALOG]:
            check(catalog(previous[CATALOG][0]) <= release)
        previous[DAEMON] = before
        changes = {}
        if manual:
            for name in (SAVER, *GRID):
                if name in files:
                    if name in GRID:
                        directory(base/"steam-grid", create=True)
                    dest = "Couchside Screensaver" if name == SAVER else name
                    previous[dest] = current(base/dest)
                    changes[dest] = (files[name], 0o755 if name == SAVER else 0o644)
        if companion and any(previous[name] != (files[name], 0o600) for name in PORTAL):
            changes.update({name: (files[name], 0o600) for name in HELPERS})
        if MENU in files:
            previous[MENU] = current(base/MENU)
            if previous[MENU] != (files[MENU], 0o644):
                changes[MENU] = (files[MENU], 0o644)
        if not before or before[0] != files[DAEMON] or (manual and before[1] != 0o755):
            changes[DAEMON] = (files[DAEMON], 0o755)
        if companion and "portal_addon.py" in changes:
            changes[CATALOG] = (files[CATALOG], 0o600)
        if changes:
            publish(base, changes, previous)
        return UPDATED if DAEMON in changes or MENU in changes or CATALOG in changes else 0


if __name__ == "__main__":
    check(sys.argv[1:] in (["install"], ["refresh"]))
    try:
        data = {k: base64.b64decode(v, validate=True) for k, v in json.load(sys.stdin).items()}
        sys.exit(install(Path.home(), data, sys.argv[1] == "install"))
    except BlockingIOError:
        sys.exit(BUSY)
