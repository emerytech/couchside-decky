"""Offline fixtures. Real disposable keys, no Steam, sudo, devices or network."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import main as plugin
import release_assets as reader
from defaults import agent_refresh as worker


def sha(data):
    return hashlib.sha256(data).hexdigest()


def payload(number=26):
    return {
        "couchsided.py": f'VERSION = "2.9.{number}"\nraise RuntimeError("never execute")\n'.encode(),
        "portal_addon.py": b'PINNED = {}  # portable\nraise RuntimeError("never execute")\n',
        "portal_shortcut.py": b"pass\n",
        "portal_display.py": b"pass\n",
        "portal-release.json": json.dumps(dict(
            version=f"1.0.0-beta.{number}", portable=True, size=16000000, archive="a"*64,
            manifest="b"*64, key=sha(reader.PUBLIC_KEY))).encode(),
    }


class Portal(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.home = root/"home"
        self.home.mkdir(mode=0o700)
        self.base = self.home/".local/opt/couchside"
        self.portal = self.base/"portal-beta"
        self.live = self.portal/"installed"
        self.data = payload()

    def install(self, manual=False):
        return worker.install(self.home, self.data, manual)

    def state(self):
        return {p.name: (p.read_bytes(), p.stat().st_mode & 0o777)
                for p in self.base.iterdir() if p.is_file()}

    def test_fresh_install_idempotent_load_and_on_demand_repair(self):
        self.assertEqual(self.install(True), worker.UPDATED)
        for name, data in self.data.items():
            self.assertEqual(self.state()[name], (data, 0o755 if name == worker.DAEMON else 0o600))
        self.assertFalse(self.live.exists())
        inode = (self.base/worker.DAEMON).stat().st_ino
        self.assertEqual(self.install(), 0)
        (self.base/"portal_display.py").unlink()
        self.assertEqual(self.install(), worker.UPDATED)
        self.assertEqual(self.install(), 0)
        self.assertEqual((self.base/"portal_display.py").read_bytes(), b"pass\n")
        self.assertEqual((self.base/worker.DAEMON).stat().st_ino, inode)
        self.assertFalse(any(self.base.rglob("*.tar")))

    def test_upgrade_from_legacy_and_preserve_live_files(self):
        self.assertEqual(worker.install(self.home, {worker.DAEMON:payload(25)[worker.DAEMON]}, True), worker.UPDATED)
        self.assertFalse(self.portal.exists())
        self.assertEqual(self.install(), worker.UPDATED)
        self.live.mkdir()
        token = self.live/"paired"
        token.write_bytes(b"retain")
        self.data = payload(27)
        with patch.object(worker, "session_open", return_value=False):
            self.assertEqual(self.install(), worker.UPDATED)
        self.assertEqual(token.read_bytes(), b"retain")
        before = self.state()
        self.data = payload(26)
        self.assertEqual(self.install(), 0)
        self.assertEqual(before, self.state())
        self.data = payload(28)
        self.data[worker.CATALOG] = payload(26)[worker.CATALOG]
        with patch.object(worker, "session_open", return_value=False), self.assertRaises(ValueError):
            self.install()
        self.assertEqual(before, self.state())

    def test_preserve_private_registrations_and_active_sessions(self):
        self.install()
        self.data = payload(27)
        addon = self.base/"portal_addon.py"
        addon.write_bytes(b'PINNED = {"host": "private"}\n')
        old = self.state()
        self.assertEqual(self.install(), worker.PRIVATE)
        self.assertEqual(old, self.state())
        addon.write_bytes(self.data["portal_addon.py"])
        self.live.mkdir()
        pin = self.live/"controller.pin"
        pin.touch()
        old = self.state()
        self.assertEqual(self.install(True), worker.PRIVATE)
        pin.unlink()
        with patch.object(worker, "session_open", return_value=True):
            self.assertEqual(self.install(), worker.BUSY)
        for path in (self.portal/"addon.lock", self.live/"launcher.lock"):
            with path.open("r+b") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    self.install()
        self.assertEqual(old, self.state())

    def test_reject_dangling_links_hardlinks_and_insecure_parent(self):
        self.install()
        self.data = payload(27)
        target = self.base/"portal_display.py"
        target.unlink()
        victim = self.home/"untouched"
        target.symlink_to(victim)
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(victim.exists())
        target.unlink()
        victim.write_bytes(b"retain")
        os.link(victim, target)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(victim.read_bytes(), b"retain")
        target.unlink()
        self.base.chmod(0o777)
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(target.exists())

    def test_active_controller_and_stream_ports_defer_update(self):
        for replies in ([b"connected"], [b"", b"streaming"], [b"", b""]):
            with patch.object(worker.subprocess, "check_output", side_effect=replies) as check:
                self.assertEqual(worker.session_open(), bool(replies[-1]))
                self.assertIn(":19781", check.call_args_list[0].args[0][-1])
                if len(replies) > 1:
                    self.assertIn(":19778", check.call_args.args[0][-1])

    def test_manual_install_rejects_partial_and_modified_registration(self):
        for name in worker.PORTAL:
            with patch.dict(self.data), self.assertRaises(ValueError):
                del self.data[name]
                self.install(True)
        for data in (b"PINNED = {'dev':True}", b"PINNED = {}\nPINNED = {'dev':True}"):
            with patch.dict(self.data, {"portal_addon.py": data}), self.assertRaises(ValueError):
                self.install()
        self.assertFalse(self.base.exists())

    def test_interrupted_rename_rolls_back_every_companion_and_daemon(self):
        self.install()
        old = self.state()
        self.data = {**payload(154), worker.MENU:b"pass\n"}
        replace = Path.replace
        for target in (*worker.HELPERS, worker.MENU, worker.DAEMON, worker.CATALOG):
            def interrupt_once(path, dest):
                if dest == self.base/target and path.name.isdecimal():
                    raise OSError("simulated write failure")
                return replace(path, dest)
            with self.subTest(target=target), patch.object(Path, "replace", interrupt_once):
                with self.assertRaises(OSError):
                    self.install()
                self.assertEqual(old, self.state())

    def test_legacy_saver_and_grid_still_install_as_user(self):
        self.data.update({name: b"art" for name in worker.GRID})
        self.data[worker.SAVER] = b"shell"
        self.install(True)
        self.assertEqual(self.state()["Couchside Screensaver"], (b"shell", 0o755))
        for name in worker.GRID:
            self.assertEqual((self.base/name).read_bytes(), b"art")

    def test_controller_upgrade_requires_matching_helper_and_preserves_prior_agent(self):
        self.data = payload(153)
        self.assertEqual(self.install(), worker.UPDATED)
        old = self.state()
        for number, helper, error in ((153, b"pass", ValueError), (154, None, ValueError),
                                      (154, b"syntax error", SyntaxError), (154, b"", ValueError)):
            self.data = payload(number)
            if helper is not None:
                self.data[worker.MENU] = helper
            with self.assertRaises(error):
                self.install()
            self.assertEqual(old, self.state())
        self.data = {**payload(154), worker.MENU:b"pass\n"}
        dest = self.base/worker.MENU
        dest.symlink_to(self.home/"target")
        with self.assertRaises(ValueError):
            self.install()
        dest.unlink()
        self.assertFalse((self.home/"target").exists())
        self.assertEqual(self.install(), worker.UPDATED)
        self.assertEqual(self.state()[worker.MENU], (b"pass\n", 0o644))
        self.assertEqual(self.install(), 0)

    def test_signed_controller_roundtrip(self):
        self.data = {**payload(154), worker.MENU:b'raise RuntimeError("never execute")\n'}
        self._roundtrip(154, worker.MENU)

    def test_signed_release_roundtrip_and_privilege_drop(self):
        self._roundtrip(26, "portal_display.py")

    def _roundtrip(self, number, repair):
        defaults = self.home/"defaults"
        defaults.mkdir()
        for name in reader.FILES:
            target = self.home/name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b'VERSION = "2.9.25"\n')
        shutil.copyfile(ROOT/"defaults/agent_refresh.py", defaults/"agent_refresh.py")
        key = self.home/"test-key"
        subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519", "-out", str(key)], check=True)
        pem = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout"])
        files = {Path(name).name:b"standard" for name in reader.FILES}
        files.update(self.data)
        files["agent-version.txt"] = f"2.9.{number}\n".encode()
        files[worker.CATALOG] = json.dumps({**json.loads(files[worker.CATALOG]), "key":sha(pem)}).encode()
        sums = self.home/"sums"
        sums.write_bytes("".join(f"{sha(v)}  {k}\n" for k,v in files.items()).encode())
        files["SHA256SUMS"] = sums.read_bytes()
        files["SHA256SUMS.sig"] = subprocess.check_output(
            ["openssl","pkeyutl","-sign","-inkey",str(key),"-rawin","-in",str(sums)])
        release = dict(draft=False, prerelease=False, tag_name=f"agent-v2.9.{number}",
                       published_at="2026-12-30T00:00:00Z")
        self.assertEqual(reader.PUBLIC_KEY, plugin.RELEASE_PUBKEY_PEM.encode())
        self.assertEqual(reader.BACKUP_KEY, plugin.RELEASE_PUBKEY_PEM_BACKUP.encode())
        # Trust only the rollover key for this fixture.
        with patch.object(reader,"BACKUP_KEY", pem), patch.object(reader,"latest_agent",return_value=release), \
                patch.object(reader,"asset",side_effect=lambda repo, release, name: files[name]):
            reader.sync(self.home)
        worker_calls = []
        real = subprocess.run
        def run(cmd, **kwargs):
            if cmd[0] != "/usr/bin/python3":
                self.assertEqual(cmd[0], "openssl")
                return real(cmd, **kwargs)
            worker_calls.append(cmd[4])
            self.assertEqual(cmd[1:3], ["-IBS", "-c"])
            self.assertEqual(kwargs.pop("user"), 1000)
            self.assertEqual(kwargs.pop("group"), 1000)
            self.assertEqual(kwargs.pop("extra_groups"), [])
            self.assertEqual(kwargs["env"], {"HOME":str(self.home), "PATH":"/usr/bin:/bin"})
            # Run the actual isolated installer as this unprivileged test user.
            return real([sys.executable, *cmd[1:]], **kwargs)
        pw = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_name="deck", pw_dir=str(self.home))
        with patch.object(plugin, "RELEASE_PUBKEY_PEM_BACKUP", pem.decode()), \
                patch.object(plugin, "UNIT_DST", str(self.home/"missing.service")), \
                patch.object(plugin.subprocess, "run", side_effect=run):
            self.assertTrue(plugin._install_agent(self.home, pw, manual=True))
            self.assertFalse(plugin._install_agent(self.home, pw, manual=False))
            # Simulate an existing install.sh installation missing one helper.
            # First reload restarts once. A second reload must leave it alone.
            (self.base/repair).unlink()
            unit = self.home/"unit"
            unit.write_text("User=deck\nExecStart=/usr/bin/python3 /agent --config /cfg\n")
            systemctl = []
            run_command = plugin._run
            def command(cmd, check=False):
                if cmd[0] == "openssl":
                    return run_command(cmd, check)
                self.assertEqual(cmd[0], "systemctl")
                systemctl.append(cmd[1])
                return subprocess.CompletedProcess(cmd, 0)
            with patch.multiple(plugin, UNIT_DST=str(unit), _plugin_dir=lambda:str(self.home),
                                _target_user=lambda:"deck", _service_user=lambda:"deck",
                                pwd=SimpleNamespace(getpwnam=lambda _:pw), _run=command,
                                _install_saber_sounds=lambda *_: None,
                                _migrate_legacy_config=lambda *_:False, _reconcile_sudoers=lambda:False):
                plugin.Plugin()._arm_on_load()
                plugin.Plugin()._arm_on_load()
            self.assertEqual(systemctl.count("restart"), 1)
            self.assertEqual((self.base/repair).read_bytes(), self.data[repair])
            self.assertEqual(worker_calls, ["install", "refresh", "refresh", "refresh"])
            self.assertFalse(any(self.home.rglob("*.tar")))
            for name in (*self.data, *plugin._PROOF):
                target = defaults/name
                old = target.read_bytes()
                target.write_bytes(b"x"*len(old))
                with self.subTest(name=name), self.assertRaises(ValueError):
                    plugin._install_agent(self.home, pw, manual=False)
                target.write_bytes(old)
            (defaults/repair).unlink()
            with self.assertRaises(FileNotFoundError):
                plugin._install_agent(self.home, pw, manual=False)
            self.assertEqual(worker_calls, ["install", "refresh", "refresh", "refresh"])


if __name__ == "__main__":
    unittest.main()
