"""Exercise the Decky boundary without service changes, real devices, or network."""
import asyncio
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as plugin


class HandheldSetup(unittest.TestCase):
    def setUp(self):
        self.pw = SimpleNamespace(pw_name="deck", pw_dir="/home/deck", pw_uid=1000, pw_gid=1000)
        self.user = self.enterContext(patch.object(plugin, "_target_user", return_value="deck"))
        self.owner = self.enterContext(patch.object(plugin, "_service_user", return_value="deck"))
        self.enterContext(patch.object(plugin.pwd, "getpwnam", return_value=self.pw))
        self.run = self.enterContext(patch.object(plugin.subprocess, "run"))
        self.run.return_value.returncode = 0

    def test_isolated_as_service_account_steam_and_bazzite(self):
        for user, base in (("deck", "/home"), ("gamer", "/var/home")):
            self.run.reset_mock()
            self.pw.pw_name = self.user.return_value = self.owner.return_value = user
            home = self.pw.pw_dir = base + "/" + user
            self.assertEqual(asyncio.run(plugin.Plugin().open_virtual_controller()), {"ok": True})
            self.assertEqual(self.run.call_count, 2)
            for action, call in zip(("check", "open"), self.run.call_args_list):
                self.assertEqual(call.args, (["/usr/bin/python3", "-IB",
                    home + "/.local/opt/couchside/couchsided.py", "--handheld-launcher", action],))
                kw = call.kwargs
                self.assertEqual((kw["user"], kw["group"], kw["extra_groups"]), (1000, 1000, []))
                self.assertEqual(kw["env"]["HOME"], home)
                self.assertEqual(kw["env"]["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1000/bus")
                self.assertEqual(kw["env"]["PATH"], "/usr/bin:/bin")
                self.assertFalse(set(kw["env"]) & {"LD_LIBRARY_PATH", "DECKY_PLUGIN_DIR", "PYTHONPATH"})
                self.assertFalse(kw.get("shell"))
                self.assertEqual(kw["stderr"], subprocess.DEVNULL)
                self.assertEqual(kw["umask"], 0o077)
                self.assertGreater(kw["timeout"], 0)

    def test_missing_service_or_account_mismatch_fails_closed(self):
        for owner in (None, "someone"):
            self.owner.return_value = owner
            self.assertFalse(plugin._open_virtual_controller()["ok"])
        self.owner.return_value = "deck"
        for field, value in (("pw_uid", 0), ("pw_gid", 0), ("pw_dir", "/tmp/user"),
                             ("pw_name", "root"), ("pw_uid", 65534)):
            with patch.object(self.pw, field, value):
                self.assertFalse(plugin._open_virtual_controller()["ok"])
        self.user.side_effect = RuntimeError("Ambiguous")
        self.assertFalse(plugin._open_virtual_controller()["ok"])
        self.run.assert_not_called()

    def test_legacy_agent_and_unsupported_hardware_never_install(self):
        for code, message in ((2, "2.9.146"), (1, "supported")):
            self.run.reset_mock()
            self.run.return_value.returncode = code
            result = plugin._open_virtual_controller()
            self.assertFalse(result["ok"])
            self.assertIn(message, result["error"])
            self.run.assert_called_once()

    def test_block_second_request_and_client_arguments(self):
        async def race():
            backend = plugin.Plugin()
            backend._controller_setup = asyncio.get_running_loop().create_future()
            self.assertFalse((await backend.open_virtual_controller())["ok"])
            with self.assertRaises(TypeError):
                await backend.open_virtual_controller("untrusted")
        asyncio.run(race())
        self.run.assert_not_called()

    def test_setup_errors_and_timeout_do_not_claim_success_or_disclose_output(self):
        for failure in (subprocess.TimeoutExpired(["private"], 115),
                        subprocess.CompletedProcess([], 1, stderr="private"), OSError("private")):
            self.run.side_effect = [subprocess.CompletedProcess([], 0), failure]
            result = plugin._open_virtual_controller()
            self.assertFalse(result["ok"])
            self.assertNotIn("private", result["error"])


if __name__ == "__main__":
    unittest.main()
