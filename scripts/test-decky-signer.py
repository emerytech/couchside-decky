"""Offline release rehearsals. Generated test key, no network or live credentials."""
import copy
import gzip
import io
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import decky_signer as s

r = s.r
HEAD = "c" * 40
OLD = "b" * 40


def contents(agent, plugin):
    data = {path: b"signed agent asset" for path in r.FILES}
    data.update({
        s.DAEMON: f'VERSION = "{agent}"\n'.encode(),
        "main.py": r.PUBLIC_KEY,
        "package.json": f'{{"version": "{plugin}"}}'.encode(),
        "dist/index.js": b"same plugin code",
    })
    return data


def archive(data, extra=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        for name in ["Couchside", "Couchside/defaults", "Couchside/dist"]:
            item = tarfile.TarInfo(name)
            item.type, item.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(item)
        for path, body in data.items():
            item = tarfile.TarInfo("Couchside/" + path)
            item.size = len(body)
            tar.addfile(item, io.BytesIO(body))
        if extra is not None:
            tar.addfile(extra)
    return stream.getvalue()


class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.key = Path(tmp.name, "test.key")
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(cls.key)], check=True)
        cls.key.chmod(0o600)
        public = subprocess.check_output(["openssl", "pkey", "-in", str(cls.key), "-pubout"])
        override = patch.object(r, "PUBLIC_KEY", public)
        override.start()
        cls.addClassCleanup(override.stop)

    def setUp(self):
        self.writes = []
        self.old = contents("2.9.150", "0.2.115")
        self.new = contents("2.9.151", "0.2.116")
        self.latest = {"tag_name": "agent-v2.9.151", "id": 1, "draft": False,
                       "name": "agent", "prerelease": False, "assets": [], "body": "", "target_commitish": HEAD}
        self.prior = dict(self.latest, id=2, tag_name="v0.2.115", assets=[])
        self.draft = dict(self.latest, id=3, draft=True, tag_name="v0.2.116",
                          author={"login":"github-actions[bot]"}, created_at="00", assets=[],
                          name="Couchside Decky plugin v0.2.116", body="Auto-built plugin bundling agent 2.9.151.")
        self.public = self.prior
        self.staged = [self.draft]
        self.run = dict(path=".github/workflows/sync-and-release.yml", head_branch="master",
                        head_sha=OLD, conclusion="success", run_started_at="01", updated_at="03")
        self.head = dict(sha=HEAD, parents=[{"sha":OLD}],
                         commit={"message":"chore: sync bundled agent to 2.9.151, plugin 0.2.116"})
        self.refs = []
        self.storage = {}
        self.stage(self.prior, self.old, True)
        self.stage(self.draft, self.new, False)
        for obj, name, func in [
            (r, "github", self.get), (r, "asset", self.download), (r, "latest_agent", lambda: self.latest),
            (r, "agent_bundle", self.bundle), (s, "upload", self.upload), (s, "write_api", self.write)
        ]:
            m = patch.object(obj, name, func)
            m.start()
            self.addCleanup(m.stop)

    def add(self, release, name, data):
        release["assets"].append(dict(name=name, size=len(data), digest=s.sha(data),
                                      id=len(self.storage)+1, state="uploaded", created_at="02"))
        self.storage[release["id"], name] = data

    def stage(self, release, data, signed):
        release["assets"] = []
        raw = archive(data)
        sums = (s.sha(raw) + "  Couchside.tar.gz\n").encode()
        self.add(release, s.ARCHIVE, raw)
        self.add(release, s.SUMS, sums)
        if signed:
            self.add(release, s.SIG, s.sign(self.key, sums))

    def bundle(self, release):
        agent = release["tag_name"][7:]
        files = contents(agent, "0.0.0")
        return agent, {path:files[path] for path in r.FILES}

    def get(self, repo, path):
        self.assertEqual(repo, r.DECKY)
        if path.startswith("actions/workflows/"):
            return {"workflow_runs":[self.run]}
        return copy.deepcopy({
            "releases/latest": self.public, "releases?per_page=10": self.staged,
            "releases/3": self.draft, "commits/master": self.head,
            "git/matching-refs/tags/v0.2.116": self.refs,
            "git/ref/tags/v0.2.116": {"object":{"sha":HEAD}}
        }[path])

    def download(self, repo, release, name):
        self.assertEqual(repo, r.DECKY)
        return self.storage[release["id"], name]

    def upload(self, rid, sig):
        self.assertEqual(rid, 3)
        self.assertNotIn((rid, s.SIG), self.storage)
        r.verify(self.storage[rid, s.SUMS], sig)
        self.add(self.draft, s.SIG, sig)
        self.writes.append("upload")

    def write(self, path, method, data):
        if path == "dispatches":
            self.assertEqual((method, data), ("POST", {"event_type":"agent-updated"}))
            self.writes.append("dispatch")
            return
        self.assertEqual((path, method, data), ("releases/3", "PATCH", {"draft":False, "make_latest":"true"}))
        self.assertIn((3, s.SIG), self.storage)
        self.writes.append("publish")
        self.public, self.staged = dict(self.draft, draft=False), []

    def test_dry_run_then_publish_once(self):
        state = {}
        self.assertIn("would sign", s.reconcile(state))
        self.assertEqual(self.writes, [])
        self.assertIn("published", s.reconcile(state, self.key))
        self.assertIn("current:", s.reconcile(state, self.key))
        self.assertIn("cached", s.reconcile(state, self.key))
        self.assertEqual(self.writes, ["upload","publish"])

    def test_catchup_does_not_spam_dispatches(self):
        self.staged = []
        state = {}
        for t in (100, 400, 1000, 1900):
            s.reconcile(state, self.key, now=t)
        self.assertEqual(self.writes, ["dispatch", "dispatch"])

    def test_resume_after_upload(self):
        self.stage(self.draft, self.new, True)
        s.reconcile({}, self.key)
        self.assertEqual(self.writes, ["publish"])

    def test_failed_verification_after_upload_stops_publish(self):
        def corrupt(rid, sig):
            self.upload(rid, sig)
            self.storage[rid, s.SIG] = b"0"*64
        with patch.object(s,"upload",corrupt), self.assertRaises(ValueError):
            s.reconcile({}, self.key)
        self.assertEqual(self.writes, ["upload"])

    def test_changed_draft_stops_publish(self):
        def replace(rid, sig):
            self.upload(rid, sig)
            self.draft["assets"][0]["id"] += 50
        with patch.object(s,"upload",replace), self.assertRaises(ValueError):
            s.reconcile({}, self.key)
        self.assertEqual(self.writes, ["upload"])

    def test_stale_or_failed_job_or_wrong_commit(self):
        for key, value in (("conclusion","failure"), ("head_sha","a"*40), ("run_started_at","03")):
            with patch.dict(self.run,{key:value}), self.assertRaises(ValueError):
                s.reconcile({}, self.key)
        self.refs = [dict(ref="refs/tags/v0.2.116", object=dict(sha=OLD))]
        with self.assertRaises(ValueError):
            s.reconcile({}, self.key)
        self.assertEqual(self.writes, [])

    def test_modified_source_art_extra_files_and_metadata(self):
        for path in ("dist/index.js", "main.py", "extra", "package.json", r.FILES[-1]):
            self.stage(self.draft, {**self.new, path:self.new.get(path,b"")+b" "}, False)
            with self.subTest(path=path), self.assertRaises(ValueError):
                s.reconcile({}, self.key)
        self.assertEqual(self.writes, [])

    def test_allow_only_complete_verified_companions_with_exact_bytes(self):
        installer = {s.REFRESH: b"reviewed installer", "main.py": r.PUBLIC_KEY+b"# agent_refresh.py"}
        self.stage(self.prior, {**self.old, **installer}, True)
        old = s.package(self.prior, signed=True)
        signed = {path: path.encode() for path in r.PORTAL_FILES}
        self.stage(self.draft, {**self.new, **installer, **signed}, False)
        candidate = s.package(self.draft, signed=False)
        version, base = self.bundle(self.latest)
        files = {**base, **signed}
        s.authorize(old, candidate, (version, files))
        for path in signed:
            with patch.dict(files, {path:b"other"}), self.assertRaises(ValueError):
                s.authorize(old, candidate, (version, files))
            with patch.dict(files), self.assertRaises(ValueError):
                del files[path]
                s.authorize(old, candidate, (version, files))
        self.assertEqual(self.writes, [])

    def test_controller_helper_requires_reviewed_installer_and_exact_bytes(self):
        portal = {path: path.encode() for path in r.PORTAL_FILES}
        menu = {r.MENU: b"verified controller helper"}
        installer = {s.REFRESH:b"installer", "main.py":r.PUBLIC_KEY+b"# agent_refresh.py"}
        version, core = self.bundle(self.latest)
        files = {**core, **portal, **menu}
        for name in ("main.py", s.REFRESH):
            self.stage(self.prior, {**self.old, **installer, **portal}, True)
            with patch.object(r, "agent_bundle", return_value=(version, files)):
                for drafts in ([], [self.draft]):
                    self.staged = drafts
                    with self.assertRaisesRegex(ValueError, "Controller management needs a reviewed"):
                        s.reconcile({}, self.key)
            installer[name] += b" controller_menu.py"
        self.stage(self.prior, {**self.old, **installer, **portal}, True)
        self.stage(self.draft, {**self.new, **installer, **portal, **menu}, False)
        old, candidate = s.package(self.prior, signed=True), s.package(self.draft, signed=False)
        s.authorize(old, candidate, (version, files))
        with patch.dict(files, {r.MENU:b"tamper"}), self.assertRaisesRegex(ValueError, "review manually"):
            s.authorize(old, candidate, (version, files))
        with self.assertRaisesRegex(ValueError, "missing previously signed controller"):
            s.check_installer(candidate[2], {**core, **portal})
        with self.assertRaisesRegex(ValueError, "incomplete signed agent"):
            s.check_installer(old[2], {**core, **menu})
        self.assertEqual(self.writes, [])

    def test_portal_needs_reviewed_installer_before_dispatch_or_signing(self):
        extras = {path: path.encode() for path in r.PORTAL_FILES}
        version, core = self.bundle(self.latest)
        self.stage(self.draft, {**self.new, **extras}, False)
        with patch.object(r, "agent_bundle", return_value=(version, {**core, **extras})):
            for drafts in ([], [self.draft]):
                self.staged = drafts
                with self.assertRaisesRegex(ValueError, "reviewed Decky installer"):
                    s.reconcile({}, self.key)
            self.staged = []
            # Copying a file alongside the legacy installer is insufficient.
            self.stage(self.prior, {**self.old, s.REFRESH: b"unused"}, True)
            with self.assertRaisesRegex(ValueError, "reviewed Decky installer"):
                s.reconcile({}, self.key)
        self.assertEqual(self.writes, [])

    def test_plugin_upgrade_requires_review_before_portal_agent_can_roll_forward(self):
        installer = {s.REFRESH: b"reviewed installer", "main.py": r.PUBLIC_KEY+b"# agent_refresh.py"}
        extras = {path: path.encode() for path in r.PORTAL_FILES}
        version, core = self.bundle(self.latest)
        self.stage(self.draft, {**self.new, **installer, **extras}, False)
        with patch.object(r, "agent_bundle", return_value=(version, {**core, **extras})):
            with self.assertRaisesRegex(ValueError, "reviewed Decky installer"):
                s.reconcile({})
            # A separately reviewed and signed plugin is now the baseline.
            self.stage(self.prior, {**self.old, **installer}, True)
            self.assertIn("would sign", s.reconcile({}))
            self.stage(self.draft, {**self.new, **installer, **extras, s.REFRESH:b"modified"}, False)
            with self.assertRaisesRegex(ValueError, "review manually"):
                s.reconcile({})
        self.assertEqual(self.writes, [])

    def test_current_check_rejects_stale_or_missing_portal_installer(self):
        extras = {path: path.encode() for path in r.PORTAL_FILES}
        self.staged = []
        self.stage(self.public, {**self.old, **extras}, True)
        self.latest["tag_name"] = "agent-v2.9.150"
        version, core = self.bundle(self.latest)
        with patch.object(r, "agent_bundle", return_value=(version, {**core, **extras})):
            with self.assertRaisesRegex(ValueError, "reviewed Decky installer"):
                s.reconcile({})
        with self.assertRaisesRegex(ValueError, "missing previously signed Portal"):
            s.reconcile({})
        self.assertEqual(self.writes, [])

    def test_untrusted_baseline_and_rollback(self):
        with self.assertRaises(ValueError):
            s.reconcile({"plugin":"0.2.116"}, self.key)
        self.storage[2,s.SIG] = b"0"*64
        with self.assertRaises(ValueError):
            s.reconcile({}, self.key)
        self.assertEqual(self.writes, [])

    def test_untrusted_archive_shapes(self):
        for name in ("Couchside/dist/index.js", "../path", "Couchside/./main.py", "/Couchside/x", "Couchside/link"):
            item = tarfile.TarInfo(name)
            if name.endswith("link"):
                item.type = tarfile.SYMTYPE
            elif name.endswith("index.js"):
                item.type, item.mode = tarfile.DIRTYPE, 0o755
            with self.subTest(name=name), self.assertRaises(ValueError):
                s.unpack(archive(self.new,item))
        with self.assertRaises(ValueError):
            s.unpack(archive(self.new)+gzip.compress(b"other"))

    def test_signature_rejects_extra_checksum_lines(self):
        with self.assertRaises(ValueError):
            s.sign(self.key, self.storage[3,s.SUMS]*2)


if __name__ == "__main__":
    unittest.main()
