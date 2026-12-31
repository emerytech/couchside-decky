#!/usr/bin/env python3
"""Exercise Decky restart policy on temporary files. No sudo or systemd calls."""

import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("main", ROOT / "main.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

# The complete 421-byte Decky 0.2.112 policy, independent of the current writer.
OLD = """# couchside: passwordless sudo for EXACTLY the service's privileged commands.
deck ALL=(root) NOPASSWD: /usr/bin/systemctl restart sddm
deck ALL=(root) NOPASSWD: /usr/bin/systemctl reboot
deck ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff
deck ALL=(root) NOPASSWD: /usr/bin/systemctl suspend
deck ALL=(root) NOPASSWD: /usr/bin/systemctl restart plugin_loader
deck ALL=(root) NOPASSWD: /etc/couchside/couchside-journal
"""
AGENT = "deck ALL=(root) NOPASSWD: /usr/bin/systemctl restart --no-block couchside.service\n"
LOADER = "deck ALL=(root) NOPASSWD: /usr/bin/systemctl restart plugin_loader\n"


class RestartGrant(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.unit = self.root / "couchside.service"
        self.unit.write_text("[Service]\nUser=deck\nExecStart=/usr/bin/python3 /agent --config /cfg\n")
        self.current = self.root / "zz-couchside"
        self.legacy = self.root / "couchside"
        self.manifest = self.root / "install-manifest"
        self.validations = []
        self.effective = "deck"
        self.untrusted = set()
        self.calls = []

        # Only simulate the system owner and systemd. Preserve real file types,
        # modes, hardlinks, atomic replacement and visudo parsing.
        def lstat(path):
            st = os.lstat(path)
            return SimpleNamespace(st_mode=st.st_mode, st_uid=int(Path(path) in self.untrusted),
                                   st_gid=0, st_nlink=st.st_nlink, st_dev=st.st_dev,
                                   st_ino=st.st_ino, st_ctime_ns=st.st_ctime_ns, st_size=st.st_size)

        fs = SimpleNamespace(**vars(os))
        fs.lstat = lstat
        fs.fchown = lambda fd, uid, gid: self.assertEqual((uid, gid), (0, 0))
        account = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_dir=str(self.root), pw_name="deck")
        ctx = patch.multiple(m, os=fs, _run=self.run_cmd, _plugin_dir=lambda: str(self.root),
                             _install_agent=lambda *_, **kw: False,  # no real account transition
                             _migrate_legacy_config=lambda *_: False, _target_user=lambda: "deck",
                             pwd=SimpleNamespace(getpwnam=lambda _: account),
                             STATE_DIR=str(self.root), UNIT_DST=str(self.unit),
                             SUDOERS_FILE=str(self.current), SUDOERS_FILE_LEGACY=str(self.legacy))
        ctx.start()
        self.addCleanup(ctx.stop)

    def run_cmd(self, cmd, check=False):
        self.calls.append(cmd)
        if cmd[:2] == ["visudo", "-cf"]:
            self.assertTrue(check)
            tmp = Path(cmd[2])
            self.assertEqual(tmp.parent, self.root)
            self.assertTrue(tmp.name.startswith("."))
            self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o440)
            self.validations.append(tmp.read_text())
            if shutil.which("visudo"):
                subprocess.run(cmd, check=True, capture_output=True)
            return subprocess.CompletedProcess(cmd, 0)
        if cmd == ["systemctl", "show", "-p", "User", "--value", "couchside.service"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.effective + "\n")
        self.assertIn(cmd[1], ("is-active", "is-enabled", "restart"))
        return subprocess.CompletedProcess(cmd, 0)

    def put(self, text=OLD, path=None, mode=0o440):
        p = path or self.current
        p.unlink(missing_ok=True)
        p.write_text(text)
        p.chmod(mode)

    def test_new_install_exact_only(self):
        self.unit.unlink()
        self.assertFalse(m._reconcile_sudoers())
        self.assertFalse(self.current.exists())
        m._reconcile_sudoers(install_user="deck")
        self.assertEqual(self.current.read_text(), OLD.replace(LOADER, LOADER + AGENT))
        self.assertEqual(self.validations, [self.current.read_text()])

    def test_load_repairs_without_restart_or_second_write(self):
        self.put()
        (self.root / "defaults").mkdir()
        (self.root / "defaults" / "couchsided.py").write_text('VERSION = "2.9.147"\n')
        dest = self.root / ".local/opt/couchside"
        dest.mkdir(parents=True)
        shutil.copyfile(self.root / "defaults/couchsided.py", dest / "couchsided.py")
        m.Plugin()._arm_on_load()
        self.assertEqual(self.current.read_text(), OLD + AGENT)
        inode = self.current.stat().st_ino
        m.Plugin()._arm_on_load()
        self.assertEqual(self.current.stat().st_ino, inode)
        self.assertEqual(self.validations, [OLD + AGENT])
        self.assertNotIn(["systemctl", "restart", "couchside.service"], self.calls)

    def test_old_path_and_agent_header(self):
        old = OLD.replace("service's", "agent's").replace(LOADER, "").rstrip()
        self.put(old, self.legacy)
        self.assertTrue(m._reconcile_sudoers())
        self.assertFalse(self.legacy.exists())
        self.assertEqual(self.current.read_text(), old + "\n" + LOADER + AGENT)

    def test_install_sh_grants_and_comments_preserved(self):
        self.manifest.write_text("token_canonical\nsudoers_grant\n")
        text = ("# couchside: allow the Couchside agent (running as deck, no TTY) to run\n"
                "# " + AGENT + "deck ALL=(root) NOPASSWD: /usr/bin/tee /etc/sddm.conf.d/"
                "zzz-couchside-session.conf\n" + OLD.split("\n", 1)[1])
        self.put(text)
        m._reconcile_sudoers(install_user="deck")
        self.assertEqual(self.current.read_text(), text + AGENT)
        m._reconcile_sudoers()
        self.assertEqual(self.validations, [text + AGENT])

    def test_opt_out_and_missing_grants(self):
        for user in (None, "deck"):
            m._reconcile_sudoers(user)
            self.assertFalse(self.current.exists())
        self.put()
        for manifest in ("token_canonical\nsystemd_unit\n", "", "sudoers_grant\n", "a" * 4100):
            self.manifest.write_text(manifest)
            for user in (None, "deck"):
                self.assertFalse(m._reconcile_sudoers(user))
        self.assertEqual(self.current.read_text(), OLD)
        self.assertEqual(self.validations, [])

    def test_legacy_and_canonical_both_installed(self):
        self.put(OLD + AGENT)
        self.put(OLD, self.legacy)
        self.assertFalse(m._reconcile_sudoers())
        self.assertEqual(self.current.read_text(), OLD + AGENT)
        self.assertFalse(self.legacy.exists())

    def test_symlinked_manifest_and_directory_are_rejected(self):
        self.put()
        self.manifest.symlink_to(self.current)
        with self.assertRaises(OSError):
            m._reconcile_sudoers()
        self.manifest.unlink()
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with patch.object(m, "SUDOERS_FILE", str(alias / self.current.name)), self.assertRaises(PermissionError):
            m._reconcile_sudoers()
        self.assertEqual(self.validations, [])

    def test_stale_or_custom_policy(self):
        for text in ("", OLD.replace("deck ALL", "other ALL"), OLD.replace("couchside:", "custom:"),
                     OLD + AGENT.replace("--no-block", "*"), OLD + "#include /custom\n",
                     OLD + AGENT.replace("NOPASSWD", "PASSWD"), OLD + AGENT.replace("deck ", "other ")):
            self.put(text)
            with self.assertRaises(ValueError):
                m._reconcile_sudoers()
            self.assertEqual(self.current.read_text(), text)
        self.assertEqual(self.validations, [])

    def test_mismatched_users_or_unit(self):
        self.put()
        with self.assertRaises(ValueError):
            m._reconcile_sudoers(install_user="another")
        self.effective = "other"
        with self.assertRaises(ValueError):
            m._reconcile_sudoers()
        self.unit.unlink()
        self.assertFalse(m._reconcile_sudoers(install_user="deck"))
        for name in ("ALL", "%wheel", "deck ", "a,b"):
            self.current.unlink(missing_ok=True)
            with self.assertRaises(ValueError):
                m._reconcile_sudoers(install_user=name)
        self.assertEqual(self.validations, [])

    def test_file_trust(self):
        self.put()
        for path in (self.current, self.unit, self.root):
            self.untrusted = {path}
            with self.assertRaises(PermissionError):
                m._reconcile_sudoers()
        self.untrusted.clear()
        for mode in (0o640, 0o460, 0o442):
            self.put(mode=mode)
            with self.assertRaises(PermissionError):
                m._reconcile_sudoers()
        self.put(path=self.legacy)
        self.current.unlink()
        self.current.symlink_to(self.legacy)
        with self.assertRaises(PermissionError):
            m._reconcile_sudoers()
        self.current.unlink()
        os.link(self.legacy, self.current)
        with self.assertRaises(PermissionError):
            m._reconcile_sudoers()
        self.assertEqual(self.legacy.read_text(), OLD)
        self.assertEqual(self.validations, [])

    def test_failed_validation_and_concurrent_edit(self):
        self.put()
        for change in ("invalid", "staged", "replace", "opt_out"):
            self.put()
            def validate(cmd, check=False):
                result = self.run_cmd(cmd, check)
                if cmd[0] == "visudo":
                    if change == "invalid":
                        raise RuntimeError("parse error")
                    if change == "replace":
                        self.put(OLD + "# owner edit\n")
                    elif change == "staged":
                        self.put("# changed after validation\n", Path(cmd[2]))
                    else:
                        self.manifest.write_text("token_canonical\n")
                return result
            with patch.object(m, "_run", validate), self.assertRaises(RuntimeError):
                m._reconcile_sudoers()
            self.assertEqual(self.current.read_text(), OLD + "# owner edit\n" if change == "replace" else OLD)
            self.assertEqual(list(self.root.glob(".couchside-*")), [])


if __name__ == "__main__":
    unittest.main()
