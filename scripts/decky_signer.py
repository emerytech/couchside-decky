"""Local release worker. Run a pinned copy, outside any Git checkout, never in CI."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

# Also works under python -I. Only import from the installed, administrator-owned copy.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_assets as r

ARCHIVE, SUMS, SIG = "Couchside.tar.gz", "SHA256SUMS", "SHA256SUMS.sig"
WORKFLOW = "sync-and-release.yml"
DAEMON = "defaults/couchsided.py"
REFRESH = "defaults/agent_refresh.py"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def unpack(data):
    """Read the exact GNU tar layout from CI in memory. No filesystem extraction."""
    decoder = zlib.decompressobj(31)
    raw = decoder.decompress(data, 32 * 1024 * 1024)
    require(decoder.eof and not decoder.unused_data and len(raw) % 512 == 0,
            "oversized, trailing or incomplete archive")
    files = {}
    offset = 0
    while raw[offset:offset+512].strip(b"\0"):
        header = raw[offset:offset+512]
        member = tarfile.TarInfo.frombuf(header, "ascii", "strict")
        name = member.name
        require(member.type in (tarfile.REGTYPE, tarfile.DIRTYPE)
                and member.tobuf(tarfile.GNU_FORMAT) == header
                and member.uid == member.gid == 0 and not member.linkname
                and not member.uname and not member.gname
                and not member.devmajor and not member.devminor
                and name not in files and len(files) < 128
                and re.fullmatch(r"Couchside(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*", name),
                "unexpected tar member or metadata")
        n = member.size
        require((member.isdir() and member.mode == 0o755 and n == 0)
                or (member.isfile() and member.mode in (0o644, 0o755) and 0 < n <= 16*1024*1024),
                "invalid member mode or size")
        offset += 512
        end = offset + n
        padded = (end + 511) // 512 * 512
        require(padded <= len(raw) and not raw[end:padded].strip(b"\0"), "invalid tar padding")
        files[name] = (member.mode, raw[offset:end])
        offset = padded
    require(len(raw)-offset >= 1024 and not raw[offset:].strip(b"\0"), "invalid tar end")
    require(files.pop("Couchside", None) == (0o755, b""), "expected Couchside directory")
    return {name[len("Couchside/"):]: item for name, item in files.items()}


def package(release, *, signed):
    payload = r.asset(r.DECKY, release, ARCHIVE)
    sums = r.asset(r.DECKY, release, SUMS)
    require(sums == (sha(payload) + "  Couchside.tar.gz\n").encode(), "unexpected checksum manifest")
    if signed:
        r.verify(sums, r.asset(r.DECKY, release, SIG))
    files = unpack(payload)
    plugin = json.loads(files["package.json"][1])["version"]
    r.version(plugin)
    require(release["tag_name"] == "v" + plugin, "plugin tag mismatch")
    require(r.PUBLIC_KEY in files["main.py"][1], "unexpected plugin trust key")
    daemon = ".".join(map(str, r._source_version(files[DAEMON][1])))
    return plugin, daemon, files, sums


def check_installer(baseline, signed_files):
    """Never advance a legacy plugin with an agent requiring new helpers.

    A new installer changes plugin code and must first enter the baseline
    through independent manual review. Merely adding the signed companions to
    a legacy archive cannot make a legacy installer understand those files.
    """
    core, portal, menu = set(r.FILES), set(r.PORTAL_FILES), {r.MENU, *r.PROOF}
    valid = (set(), portal, menu, portal | menu)
    require(core.issubset(signed_files) and set(signed_files) - core in valid,
            "incomplete signed agent")
    existing = set(baseline) & set(r.COMPANIONS)
    require(existing in valid, "incomplete signed agent baseline")
    require(r.MENU not in existing or r.MENU in signed_files, "missing previously signed controller helper")
    require(existing.issubset(signed_files), "missing previously signed Portal setup")
    if portal.issubset(signed_files) or r.MENU in signed_files:
        require(REFRESH in baseline and baseline[REFRESH][0] == 0o644
                and bool(baseline[REFRESH][1]) and b"agent_refresh.py" in baseline["main.py"][1],
                "Portal needs a reviewed Decky installer baseline before automatic updates")
    if r.MENU in signed_files:
        require(all(b"controller_menu.py" in baseline[name][1] for name in ("main.py", REFRESH)),
                "Controller management needs a reviewed Decky installer baseline before automatic updates")


def authorize(previous, candidate, bundle):
    """Allow a patch bump and precisely the independently signed agent inputs."""
    old, before, baseline, _ = previous
    new, after, actual, sums = candidate
    major, minor, patch = r.version(old)
    require(new == f"{major}.{minor}.{patch+1}", "expected the next Decky patch")
    require(after == bundle[0] and r.version(after) > r.version(before),
            "expected a newer, matching agent")
    expected = dict(baseline)
    check_installer(baseline, bundle[1])
    for name, data in bundle[1].items():
        # The optional set can be introduced only at the exact reviewed paths.
        mode = 0o644 if name in r.COMPANIONS else baseline[name][0]
        expected[name] = (mode, data)
    mode, manifest = baseline["package.json"]
    entry = f'"version": "{old}"'.encode()
    require(manifest.count(entry) == 1, "unexpected package version field")
    expected["package.json"] = (mode, manifest.replace(entry, f'"version": "{new}"'.encode()))
    require(actual == expected, "plugin code, assets, metadata or permissions changed; review manually")
    return sums


def sign(key, sums):
    # Never pass arbitrary remote bytes or a GitHub credential to openssl.
    require(re.fullmatch(rb"[0-9a-f]{64}  Couchside\.tar\.gz\n", sums), "invalid signing input")
    require(key.is_file() and not key.is_symlink() and not key.stat().st_mode & 0o027,
            "check private key permissions")
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / SUMS
        source.write_bytes(sums)
        sig = subprocess.check_output(
            ["openssl", "pkeyutl", "-sign", "-inkey", str(key), "-rawin", "-in", str(source)],
            input=b"", env={k: v for k, v in os.environ.items() if k in ("PATH", "OPENSSL_CONF")},
            timeout=15)
    r.verify(sums, sig)
    return sig


def write_api(path, method, data):
    require(path == "dispatches" or re.fullmatch(r"releases/[1-9][0-9]*", path), "unexpected write")
    command = ["gh", "api", "--hostname", "github.com", "--method", method,
               f"repos/{r.DECKY}/{path}", "--input", "-"]
    subprocess.run(command, input=json.dumps(data).encode(), check=True,
                   stdout=subprocess.DEVNULL, timeout=60)


def upload(release_id, signature):
    # Address the exact draft by ID. No delete or overwrite on retries.
    require(type(release_id) is int and release_id > 0, "invalid release ID")
    url = f"https://uploads.github.com/repos/{r.DECKY}/releases/{release_id}/assets?name={SIG}"
    subprocess.run(["gh", "api", "--method", "POST", "-H", "Content-Type: application/octet-stream",
                    "-H", f"Content-Length: {len(signature)}", url, "--input", "-"],
                   input=signature, check=True, timeout=60,
                   stdout=subprocess.DEVNULL)


def snapshot(rel, omit_sig=False):
    assets = sorted((a["name"], a["id"], a["size"], a["digest"], a["state"])
                    for a in rel["assets"] if not (omit_sig and a["name"] == SIG))
    fields = [rel[k] for k in ("id", "tag_name", "draft", "prerelease", "target_commitish", "name", "body")]
    return sha(json.dumps([fields, assets], sort_keys=True).encode())


def check_build(draft, plugin, agent):
    target = draft["target_commitish"]
    require(draft["draft"] is True and draft["prerelease"] is False
            and draft["author"]["login"] == "github-actions[bot]"
            and draft["tag_name"] == "v" + plugin
            and sorted(a["name"] for a in draft["assets"]) in
            (sorted([ARCHIVE, SUMS]), sorted([ARCHIVE, SUMS, SIG]))
            and draft["name"] == f"Couchside Decky plugin v{plugin}"
            and f"bundling agent {agent}." in draft["body"]
            and re.fullmatch("[0-9a-f]{40}", target), "unexpected draft")
    refs = r.github(r.DECKY, "git/matching-refs/tags/v" + plugin)
    require(all(ref["object"]["sha"] == target for ref in refs
                if ref["ref"] == "refs/tags/v" + plugin), "tag already points elsewhere")
    commit = r.github(r.DECKY, "commits/master")
    require(commit["sha"] == target and len(commit["parents"]) == 1
            and commit["commit"]["message"].splitlines()[0] ==
            f"chore: sync bundled agent to {agent}, plugin {plugin}",
            "draft is not the current sync commit")
    runs = r.github(r.DECKY, f"actions/workflows/{WORKFLOW}/runs?branch=master&per_page=30")
    built = [a["created_at"] for a in draft["assets"] if a["name"] in (ARCHIVE, SUMS)]
    require(all(a["state"] == "uploaded" for a in draft["assets"]),
            "unfinished release asset; check for a failed upload")
    require(any(run["head_sha"] in (commit["parents"][0]["sha"], target)
                and run["path"] == ".github/workflows/" + WORKFLOW
                and run["head_branch"] == "master" and run["conclusion"] == "success"
                and all(run["run_started_at"] <= t <= run["updated_at"] for t in built)
                for run in runs["workflow_runs"]), "waiting for a matching successful build")


def finish(draft, prior, candidate, sums, key):
    plugin, agent = candidate[:2]
    check_build(draft, plugin, agent)
    rid = draft["id"]
    require(type(rid) is int and rid > 0, "bad release ID")
    path = f"releases/{rid}"

    def unchanged():
        current = r.github(r.DECKY, path)
        require(snapshot(current, True) == snapshot(draft, True)
                and snapshot(r.github(r.DECKY, "releases/latest")) == snapshot(prior),
                "draft or previous release changed")
        return current

    current = unchanged()
    if not any(a["name"] == SIG for a in current["assets"]):
        upload(rid, sign(key, sums))
    # A failure between upload and publish resumes here without signing again.
    signed = unchanged()
    require(package(signed, signed=True)[3] == sums, "signed draft readback mismatch")
    check_build(signed, plugin, agent)
    require(snapshot(unchanged()) == snapshot(signed), "signature changed")
    write_api(path, "PATCH", {"draft": False, "make_latest": "true"})
    public = r.github(r.DECKY, "releases/latest")
    require(public["id"] == rid and not public["draft"] and not public["prerelease"]
            and public["tag_name"] == "v" + plugin and package(public, signed=True)[3] == sums,
            "published download differs or is not yet visible")
    require(r.github(r.DECKY, "git/ref/tags/v" + plugin)["object"]["sha"] == draft["target_commitish"],
            "unexpected published tag target")
    return public


def reconcile(state, key=None, now=None):
    now = int(time.time()) if now is None else now
    prior = r.github(r.DECKY, "releases/latest")
    latest = r.latest_agent()
    fingerprint = snapshot(prior) + snapshot(latest)
    drafts = [d for d in r.github(r.DECKY, "releases?per_page=10") if d["draft"]]
    if not drafts and state.get("verified") == fingerprint and 0 <= now - state["checked"] < 86400:
        return "current (cached)"
    require(not prior["draft"] and not prior["prerelease"], "no stable baseline")
    baseline = package(prior, signed=True)
    plugin, agent = baseline[:2]
    require(r.version(plugin) >= r.version(state.get("plugin", "0.2.115"))
            and r.version(agent) >= r.version(state.get("agent", "2.9.150")),
            "release rollback detected")
    latest_version = latest["tag_name"][len("agent-v"):]
    require(r.version(latest_version) >= r.version(agent), "agent rollback detected")
    state.update(plugin=plugin, agent=agent)
    if latest_version == agent:
        require(not drafts, "a plugin-only draft needs local review and manual signing")
        signed_files = r.agent_bundle(latest)[1]
        check_installer(baseline[2], signed_files)
        require(set(baseline[2]) & set(r.COMPANIONS) == set(signed_files) & set(r.COMPANIONS),
                "released companions differ from signed agent")
        require(all(baseline[2][name][1] == data for name, data in signed_files.items()),
                "released bundle differs from the signed agent")
        state.update(verified=fingerprint, checked=now)
        return f"current: Decky {plugin}, agent {agent}"

    if not drafts:
        # Verify both sides before dispatch, including when a new Linux release
        # becomes public ahead of a change to the Decky installer.
        check_installer(baseline[2], r.agent_bundle(latest)[1])
        if key is None:
            return "would request a build"
        if state.get("requested") == fingerprint and 0 <= now-state["requested_at"] < 1800:
            return "waiting for a draft"
        write_api("dispatches", "POST", {"event_type": "agent-updated"})
        state.update(requested=fingerprint, requested_at=now)
        return f"requested sync for agent {latest_version}"

    require(len(drafts) == 1, "review multiple outstanding drafts")
    draft = drafts[0]
    candidate = package(draft, signed=False)
    # An earlier draft may have finished while this host was away.
    version = candidate[1]
    require(r.version(agent) < r.version(version) <= r.version(latest_version), "unexpected agent version")
    source = latest if version == latest_version else r.github(r.AGENT, "releases/tags/agent-v" + version)
    sums = authorize(baseline, candidate, r.agent_bundle(source))
    if key is None:
        check_build(draft, *candidate[:2])
        return "would sign and publish a verified draft"
    finish(draft, prior, candidate, sums, key)
    state.update(plugin=candidate[0], agent=version)
    state.pop("verified", None)
    return f"published and verified Decky {candidate[0]}, agent {version}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="allow dispatch, signing and publication")
    parser.add_argument("--credentials", type=Path, help="private directory containing github and release.key")
    parser.add_argument("--state", type=Path, help="private directory for local state")
    args = parser.parse_args()
    if args.apply and not (args.credentials and args.state):
        parser.error("--apply requires --credentials and --state")
    os.umask(0o077)
    if args.credentials:
        os.environ["GH_TOKEN"] = (args.credentials / "github").read_text().strip()
    if not args.apply:
        print(reconcile({}))
        return
    with (args.state / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = args.state / "status.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        try:
            state["result"] = reconcile(state, args.credentials / "release.key")
            if state["result"] != "current (cached)":
                print(time.strftime("%Y-%m-%d %H:%M:%S"), state["result"], flush=True)
        except Exception as exc:
            state["result"] = "blocked: " + type(exc).__name__
            raise
        finally:
            state["last_poll"] = int(time.time())
            tmp = path.with_suffix(".new")
            tmp.write_text(json.dumps(state, sort_keys=True) + "\n")
            tmp.replace(path)


if __name__ == "__main__":
    main()
