"""Read signed GitHub release assets. Never import or execute downloaded code."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile


AGENT = "emerytech/couchside"
DECKY = "emerytech/couchside-decky"
PUBLIC_KEY = b"""-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEA+9aBnheHC7N3J9JNfkP2PoBf89SCkBxmqlZ/2lrcwGA=
-----END PUBLIC KEY-----
"""

# The Linux release flattens these files. Only these fixed paths may be written.
FILES = (
    "defaults/couchsided.py",
    "defaults/couchside.service",
    "defaults/couchside-screensaver.sh",
    "defaults/crimson-saber/ignition.wav",
    "defaults/crimson-saber/deactivation.wav",
    "defaults/crimson-saber/deactivation-menu.wav",
    "defaults/steam-grid/screensaver-portrait.png",
    "defaults/steam-grid/screensaver-landscape.png",
    "defaults/steam-grid/screensaver-logo.png",
)


def _get(repo, path, accept):
    if repo not in (AGENT, DECKY):
        raise ValueError("unexpected repository")
    return subprocess.check_output([
        "gh", "api", "--hostname", "github.com", "--method", "GET",
        "-H", "Accept: " + accept, f"repos/{repo}/{path.lstrip('/')}",
    ], timeout=90)


def github(repo, path):
    return json.loads(_get(repo, path, "application/vnd.github+json"))


def asset(repo, release, name):
    """Use the asset ID so the same checks work on private release drafts."""
    matches = [a for a in release["assets"] if a["name"] == name]
    if len(matches) != 1:
        raise ValueError(f"missing or duplicate asset: {name}")
    item = matches[0]
    ident, size = item["id"], item["size"]
    if (type(ident) is not int or ident <= 0 or item["state"] != "uploaded"
            or type(size) is not int or not 0 < size <= 30 * 1024 * 1024
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "")):
        raise ValueError(f"invalid asset metadata: {name}")
    data = _get(repo, f"releases/assets/{ident}", "application/octet-stream")
    if len(data) != size or "sha256:" + hashlib.sha256(data).hexdigest() != item["digest"]:
        raise ValueError(f"download mismatch: {name}")
    return data


def verify(sums: bytes, sig: bytes):
    if not 0 < len(sums) <= 65536 or len(sig) != 64:
        raise ValueError("invalid checksum manifest or signature size")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "public.pem").write_bytes(PUBLIC_KEY)
        (root / "sums").write_bytes(sums)
        (root / "sig").write_bytes(sig)
        result = subprocess.run([
            "openssl", "pkeyutl", "-verify", "-pubin", "-inkey", "public.pem",
            "-rawin", "-in", "sums", "-sigfile", "sig",
        ], cwd=root, capture_output=True, timeout=15)
        if result.returncode:
            raise ValueError("invalid release signature")


def version(v: str):
    if not isinstance(v, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", v):
        raise ValueError("expected X.Y.Z version")
    return tuple(map(int, v.split(".")))


def _linux_version(release):
    if (release["draft"] is not False or release["prerelease"] is not False
            or not release["published_at"] or not release["tag_name"].startswith("agent-v")):
        raise ValueError("expected a published stable Linux agent release")
    v = release["tag_name"][len("agent-v"):]
    version(v)
    return v


def latest_agent():
    # /releases/latest can be a Windows or app release carrying old Linux assets.
    page = 1
    while True:
        releases = github(AGENT, f"releases?per_page=20&page={page}")
        if not isinstance(releases, list):
            raise ValueError("invalid GitHub release list")
        for release in releases:
            if (release["draft"] is False and release["prerelease"] is False
                    and release["tag_name"].startswith("agent-v")):
                _linux_version(release)
                return release
        if len(releases) < 20:
            raise ValueError("no published stable Linux agent release")
        page += 1


def _source_version(source):
    lines = re.findall(rb"^VERSION\b.*$", source, re.MULTILINE)
    if len(lines) != 1:
        raise ValueError("expected one agent VERSION")
    match = re.fullmatch(rb'VERSION *= *"([0-9.]+)"', lines[0])
    if not match:
        raise ValueError("malformed agent VERSION")
    return version(match[1].decode("ascii"))


def agent_bundle(release):
    v = _linux_version(release)
    sums = asset(AGENT, release, "SHA256SUMS")
    verify(sums, asset(AGENT, release, "SHA256SUMS.sig"))
    hashes = {}
    for line in sums.decode("ascii").splitlines():
        entry = re.fullmatch(r"([0-9a-f]{64})  ([a-zA-Z0-9][a-zA-Z0-9._-]*)", line)
        if not entry or entry[2] in hashes:
            raise ValueError("invalid or duplicate checksum entry")
        hashes[entry[2]] = entry[1]

    def checked(name):
        if name not in hashes:
            raise ValueError(f"unsigned asset: {name}")
        data = asset(AGENT, release, name)
        if hashlib.sha256(data).hexdigest() != hashes[name]:
            raise ValueError(f"signed checksum mismatch: {name}")
        return data

    if checked("agent-version.txt") != (v + "\n").encode("ascii"):
        raise ValueError("agent-version.txt disagrees with release tag")
    bundle = {path: checked(Path(path).name) for path in FILES}
    if _source_version(bundle["defaults/couchsided.py"]) != version(v):
        raise ValueError("agent source disagrees with release tag")
    return v, bundle


def sync(root: Path):
    v, bundle = agent_bundle(latest_agent())
    root = root.resolve()
    for path in bundle:
        target = root / path
        if target.resolve() != target or not target.is_file():
            raise ValueError(f"not a regular checkout file: {path}")
    current = {path: (root / path).read_bytes() for path in bundle}
    installed = _source_version(current["defaults/couchsided.py"])
    if version(v) < installed:
        raise ValueError("refusing to downgrade the bundled agent")
    if version(v) == installed and current != bundle:
        raise ValueError("bundled assets changed without an agent version bump")
    for path, data in bundle.items():
        if current[path] != data:
            (root / path).write_bytes(data)
    return v


if __name__ == "__main__":
    if sys.argv[1:] != ["sync"]:
        sys.exit("usage: release_assets.py sync")
    print(sync(Path(__file__).resolve().parents[1]))
