"""Offline checks for the shared release reader and Decky bundle sync."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_assets as r


RELEASE = dict(tag_name="agent-v2.9.150", draft=False, prerelease=False,
               published_at="2026-12-28T23:00:35Z")


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Reader(unittest.TestCase):
    def test_versions(self):
        self.assertGreater(r.version("2.9.100"), r.version("2.9.99"))
        for v in ("v1.2.3", "1.2", "1.02.3", "1.2.3-dev", "1.2.3\n", "1.2.３", None):
            with self.subTest(v=v), self.assertRaises(ValueError):
                r.version(v)

    def test_real_public_decky_signature(self):
        # Published SHA256SUMS and SHA256SUMS.sig from Decky v0.2.115.
        sums = b"0282a6315314a9cd5e6a2060ab85ad23b65112b24b4a07150c2194343f6e63a2  Couchside.tar.gz\n"
        sig = bytes.fromhex("aa4c64a6ade3bc2d7e0b3d91a12e0b3ddd512d16a873d9485ad8c4ac2461"
                            "948c76084cf11863c82c41742529f3d89e608a7c6ff8faac5c8cf61be71897edde07")
        self.assertIn(r.PUBLIC_KEY, (Path(__file__).resolve().parents[1] / "main.py").read_bytes())
        r.verify(sums, sig)
        for data, signature in ((sums.upper(), sig), (sums, sig[::-1]), (sums, sig[:-1])):
            with self.assertRaises(ValueError):
                r.verify(data, signature)

    def test_select_only_published_linux_agent(self):
        windows = dict(RELEASE, tag_name="agent-win-v0.4.18")
        first = [windows, dict(RELEASE, draft=True), dict(RELEASE, prerelease=True)] + [windows] * 17
        with patch.object(r, "github", side_effect=[first, [RELEASE]]) as fetch:
            self.assertEqual(r.latest_agent(), RELEASE)
            self.assertEqual(fetch.call_count, 2)
        with patch.object(r, "github", return_value=[windows]), self.assertRaises(ValueError):
            r.latest_agent()
        for field in (dict(draft=True), dict(prerelease=True), dict(tag_name="agent-v1.2.3-beta"),
                      dict(published_at=None), dict(tag_name="v2.9.150")):
            with patch.object(r, "asset") as fetch, self.assertRaises(ValueError):
                r.agent_bundle(dict(RELEASE, **field))
            fetch.assert_not_called()

    def test_draft_assets_by_id_and_digest(self):
        item = dict(name="test", id=33, size=3, state="uploaded", digest="sha256:" + digest(b"abc"))
        with patch.object(r, "_get", return_value=b"abc") as get:
            self.assertEqual(r.asset(r.DECKY, dict(draft=True, assets=[item]), "test"), b"abc")
            get.assert_called_once_with(r.DECKY, "releases/assets/33", "application/octet-stream")
            for changes in (dict(state="new"), dict(id=True), dict(id=-1), dict(size=2),
                            dict(digest=None), dict(size=1 << 30), dict(digest="sha256:" + "0" * 64)):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    r.asset(r.DECKY, dict(assets=[dict(item, **changes)]), "test")
            for assets in ([], [item, item]):
                with self.assertRaises(ValueError):
                    r.asset(r.DECKY, dict(assets=assets), "test")


class Bundle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.files = {Path(p).name: p.encode() for p in r.FILES}
        self.files["couchsided.py"] = b'VERSION = "2.9.150"\nraise RuntimeError("never execute")\n'
        self.files["agent-version.txt"] = b"2.9.150\n"
        for path in r.FILES:
            dest = self.root / path
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(b'VERSION = "2.9.149"\n')
        self.player = self.root / "defaults/couchside-screensaver.sh"
        self.player.chmod(0o755)
        self.original = self.state()
        self.sums = self.manifest()
        for name, kwargs in (
            ("latest_agent", dict(return_value=RELEASE)),
            ("asset", dict(side_effect=self.fetch)),
            ("verify", {}),
        ):
            mock = patch.object(r, name, **kwargs)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def state(self):
        return {path: (self.root / path).read_bytes() for path in r.FILES}

    def manifest(self):
        return "".join(f"{digest(v)}  {k}\n" for k, v in self.files.items()).encode()

    def fetch(self, repo, release, name):
        self.assertEqual((repo, release), (r.AGENT, self.latest_agent.return_value))
        if name == "SHA256SUMS":
            return self.sums
        if name == "SHA256SUMS.sig":
            return b"s" * 64
        return self.files[name]

    def test_sync_all_nine_and_repeat(self):
        self.assertEqual(r.sync(self.root), "2.9.150")
        self.verify.assert_called_once_with(self.sums, b"s" * 64)
        self.assertFalse((self.root/r.MENU).exists())
        self.assertEqual(len(self.state()), 9)
        self.assertEqual(self.state(), {p: self.files[Path(p).name] for p in r.FILES})
        self.assertEqual(self.player.stat().st_mode & 0o777, 0o755)
        self.assertEqual(r.sync(self.root), "2.9.150")

    def test_signed_controller_helper_required_for_154(self):
        self.latest_agent.return_value = dict(RELEASE, tag_name="agent-v2.9.154")
        self.files["couchsided.py"] = b'VERSION = "2.9.154"\n'
        self.files["agent-version.txt"] = b"2.9.154\n"
        self.sums = self.manifest()
        with self.assertRaisesRegex(ValueError, "unsigned asset: controller_menu"):
            r.sync(self.root)
        name = "controller_menu.py"
        for data, error in ((b"", ValueError), (b"a"*(1 + (1<<20)), ValueError),
                            (b"invalid syntax!", SyntaxError)):
            self.files[name] = data
            self.sums = self.manifest()
            with self.assertRaises(error):
                r.sync(self.root)
        self.files[name] = b'raise RuntimeError("never execute")\n'
        self.sums = self.manifest()
        with patch.dict(self.files, {name:b"tampered"}), self.assertRaisesRegex(ValueError, "mismatch"):
            r.sync(self.root)
        dest = self.root/r.MENU
        dest.symlink_to(self.root/"absent")
        with self.assertRaises(ValueError):
            r.sync(self.root)
        dest.unlink()
        self.assertEqual(self.state(), self.original)
        for _ in range(2):
            self.assertEqual(r.sync(self.root), "2.9.154")
            self.assertEqual(dest.read_bytes(), self.files[name])
            self.assertEqual((self.root/r.PROOF[0]).read_bytes(), self.sums)

    def test_legacy_cannot_introduce_controller_helper(self):
        self.latest_agent.return_value = dict(RELEASE, assets=[{"name":"controller_menu.py"}])
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.state(), self.original)

    def portal(self):
        self.verify.return_value = r.PUBLIC_KEY
        self.files.update({
            "portal_addon.py": b'PINNED = {}  # portable\nraise RuntimeError("do not execute")\n',
            "portal_display.py": b"pass\n",
            "portal_shortcut.py": b"pass\n",
            "portal-release.json": json.dumps(dict(
                portable=True, version="1.0.0-beta.17", archive="a"*64, manifest="b"*64,
                key=digest(r.PUBLIC_KEY), size=12345678)).encode(),
        })
        self.sums = self.manifest()

    def test_optional_setup_and_signed_proof_only(self):
        self.portal()
        r.sync(self.root)
        r.sync(self.root)
        for path in r.PORTAL_FILES:
            self.assertTrue((self.root / path).is_file())
        self.assertEqual((self.root / "defaults/portal-SHA256SUMS").read_bytes(), self.sums)
        self.assertFalse(any(call.args[-1].endswith(".tar") for call in self.asset.call_args_list))
        self.assertFalse(list(self.root.rglob("*.tar")))

    def test_runtime_never_downloaded_even_if_present_in_manifest(self):
        self.portal()
        self.sums += b"b"*64 + b"  Couchside-Portal.tar\n"
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.sums = self.manifest() + b"a"*64 + b"  Couchside-Portal.tar\n"
        r.sync(self.root)
        self.assertFalse(any(call.args[-1].endswith(".tar") for call in self.asset.call_args_list))

    def test_unsigned_partial_tampered_and_mixed_companions_stop_before_writes(self):
        self.portal()
        self.latest_agent.return_value = dict(RELEASE, assets=[{"name":"portal_addon.py"}])
        valid = self.sums
        for name in r.PORTAL:
            self.sums = b"".join(line for line in valid.splitlines(True) if not line.endswith(name.encode()+b"\n"))
            with self.subTest(name=name), self.assertRaises(ValueError):
                r.sync(self.root)
            self.sums = valid
            with patch.dict(self.files, {name:b"other"}), self.assertRaises(ValueError):
                r.sync(self.root)
        self.sums = b"".join(line for line in valid.splitlines(True) if b"portal" not in line)
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.state(), self.original)
        self.assertFalse(any((self.root / path).exists() for path in r.PORTAL_FILES))

    def test_private_pin_wrong_key_and_invalid_metadata_rejected_even_if_signed(self):
        self.portal()
        meta = json.loads(self.files["portal-release.json"])
        for change in (dict(key=digest(r.BACKUP_KEY)), dict(size=True), dict(size=257<<20),
                       dict(portable=False), dict(version="../relative"), dict(archive="invalid"),
                       dict(extra=True)):
            with patch.dict(self.files, {"portal-release.json":json.dumps({**meta, **change}).encode()}):
                self.sums = self.manifest()
                with self.subTest(change=change), self.assertRaises(ValueError):
                    r.sync(self.root)
        self.files["portal_addon.py"] = b'PINNED = {"host":"test"}\n'
        self.sums = self.manifest()
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.state(), self.original)

    def test_existing_setup_cannot_disappear_or_be_replaced_through_a_link(self):
        self.portal()
        linked = self.root / "defaults/portal_display.py"
        linked.symlink_to(self.root / "missing")
        with self.assertRaises(ValueError):
            r.sync(self.root)
        linked.unlink()
        r.sync(self.root)
        for name in r.PORTAL:
            del self.files[name]
        self.sums = self.manifest()
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertTrue(linked.exists())

    def test_failed_signature_stops_before_payload(self):
        self.verify.side_effect = ValueError("bad signature")
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.asset.call_count, 2)
        self.assertEqual(self.state(), self.original)

    def test_bad_manifest_or_last_file_never_partially_updates(self):
        valid = self.sums
        for self.sums in (valid + valid, valid.rsplit(b"\n", 2)[0], valid + b"malformed\n"):
            with self.assertRaises(ValueError):
                r.sync(self.root)
        self.sums = valid
        self.files["screensaver-logo.png"] += b"changed"
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.state(), self.original)

    def test_signed_version_mismatch(self):
        for name in ("agent-version.txt", "couchsided.py"):
            with patch.dict(self.files, {name: self.files[name].replace(b"150", b"151")}):
                self.sums = self.manifest()
                with self.assertRaises(ValueError):
                    r.sync(self.root)
        self.assertEqual(self.state(), self.original)

    def test_reject_downgrade_and_unversioned_asset_change(self):
        for v in ("2.9.151", "2.9.150"):
            (self.root / "defaults/couchsided.py").write_bytes(f'VERSION = "{v}"\n'.encode())
            before = self.state()
            with self.assertRaises(ValueError):
                r.sync(self.root)
            self.assertEqual(self.state(), before)

    def test_reject_symlink_before_any_writes(self):
        art = self.root / "defaults/steam-grid/screensaver-logo.png"
        art.unlink()
        art.symlink_to(self.player)
        with self.assertRaises(ValueError):
            r.sync(self.root)
        self.assertEqual(self.state(), self.original)


if __name__ == "__main__":
    unittest.main()
