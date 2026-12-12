from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from scripts import vista_tunnel as tunnel


class ProviderTests(unittest.TestCase):
    def test_commands_keep_provider_tokens_in_private_config(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(
            tunnel.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}",
        ):
            config = Path(folder) / "provider.conf"
            config.touch(mode=0o600)
            for provider, flags in (
                ("cpolar", ["start", f"-config={config}", "vista-m2"]),
                ("natapp", [f"-config={config}", "-log=none"]),
                ("frpc", ["-c", str(config)]),
            ):
                with self.subTest(provider=provider):
                    settings = tunnel.Provider(provider, "vista.example.com", str(config))
                    self.assertEqual(settings.command("m2"), [f"/usr/bin/{provider}", *flags])
            config.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "owner-only"):
                settings.command("m2")

    @patch.object(tunnel.shutil, "which", return_value="/usr/bin/ssh")
    def test_ssh_vps_binds_remote_loopback_and_requires_host_key_verification(self, _which):
        settings = tunnel.Provider(
            "ssh-vps", "vista.example.com", ssh_host="user@vps.example.com", remote_port=18765,
        )
        command = settings.command("m2")
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertEqual(command[-3:], ["-R", "127.0.0.1:18765:127.0.0.1:8765", "user@vps.example.com"])

    @patch.object(tunnel.shutil, "which", return_value="/usr/bin/ssh")
    def test_domain_does_not_allow_a_path_or_transport(self, _which):
        for domain in ("https://vista.example.com", "vista.example.com/other", "vista.example.com:80"):
            with self.subTest(domain=domain), self.assertRaisesRegex(ValueError, "fixed HTTPS hostname"):
                tunnel.Provider("ssh-vps", domain).command("m2")

    def test_plaintext_must_deny_or_redirect_to_same_https_domain(self):
        host = "vista.example.com"
        for response in (
            tunnel.Response(403), tunnel.Response(-1), tunnel.Response(404),
            tunnel.Response(308, location=f"https://{host}/"),
        ):
            with self.subTest(response=response):
                self.assertTrue(tunnel.plaintext_is_safe(host, response, fixed=True))
        for response in (
            tunnel.Response(200), tunnel.AUTH_CHALLENGE,
            tunnel.Response(308, location="https://other.example.com/"),
            tunnel.Response(308, location=f"http://{host}/"),
        ):
            with self.subTest(response=response):
                self.assertFalse(tunnel.plaintext_is_safe(host, response, fixed=True))
        self.assertFalse(tunnel.plaintext_is_safe(host, tunnel.Response(404), fixed=False))


class TunnelSessionTests(unittest.TestCase):
    def test_fixed_worker_verifies_local_and_public_auth_before_publishing(self):
        host = "vista.example.com"
        auth = {"Authorization": "Basic dGVzdDp0ZXN0"}
        completed = False

        def publish(name, status, url=None):
            nonlocal completed
            if status == "online":
                self.assertEqual(name, "m2")
                self.assertEqual(url, f"https://{host}/")
                completed = True

        with (
            patch.object(tunnel, "auth_header", return_value=auth),
            patch.object(tunnel, "probe", side_effect=(
                tunnel.Response(200), tunnel.AUTH_CHALLENGE, tunnel.AUTH_CHALLENGE,
                tunnel.Response(308, location=f"https://{host}/"), tunnel.Response(404),
                tunnel.Response(200),
            )) as probe,
            patch.object(tunnel, "publish", side_effect=publish),
        ):
            command = [sys.executable, "-c", "import time; time.sleep(10)"]
            self.assertTrue(tunnel.run_session("m2", host, command, lambda: completed))
        self.assertEqual(probe.call_args_list, [
            call("127.0.0.1", 8765, headers=auth),
            call("127.0.0.1", 8765),
            call(host, 443, tls=True),
            call(host, 80, headers={"X-Forwarded-Proto": "https"}),
            call(host, 80),
            call(host, 443, tls=True, headers=auth),
        ])

    def test_successful_switch_saves_settings_for_future_starts(self):
        candidate = tunnel.Provider(
            "ssh-vps", "vista.example.com", ssh_host="my-vps", remote_port=18765,
        )
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(tunnel, "STATE", Path(folder)),
            patch.object(tunnel.shutil, "which", return_value="/usr/bin/ssh"),
            patch.object(tunnel, "authenticated_origin", return_value=True),
            patch.object(tunnel, "auth_header", return_value={}),
            patch.object(tunnel, "probe", return_value=tunnel.Response(200)),
            patch.object(tunnel, "locked_state", return_value=nullcontext({"m2": {"pid": None}})),
            patch.object(tunnel, "start") as start,
            patch.object(tunnel, "wait_for_online", return_value=True),
        ):
            tunnel.switch("m2", candidate)
            start.assert_called_once_with("m2", candidate)
            self.assertEqual(tunnel.saved_provider("m2"), candidate)
            self.assertEqual(tunnel.saved_provider("m3"), tunnel.Provider())

    def test_failed_switch_restores_previous_provider_without_saving_candidate(self):
        previous = tunnel.Provider()
        candidate = tunnel.Provider(
            "ssh-vps", "vista.example.com", ssh_host="my-vps", remote_port=18765,
        )
        with (
            patch.object(tunnel.shutil, "which", return_value="/usr/bin/ssh"),
            patch.object(tunnel, "authenticated_origin", return_value=True),
            patch.object(tunnel, "auth_header", return_value={}),
            patch.object(tunnel, "probe", return_value=tunnel.Response(200)),
            patch.object(tunnel, "saved_provider", return_value=previous),
            patch.object(tunnel, "locked_state", return_value=nullcontext({"m2": {"pid": 17}})),
            patch.object(tunnel, "start") as start,
            patch.object(tunnel, "stop") as stop,
            patch.object(tunnel, "wait_for_online", side_effect=(False, True)),
            patch.object(tunnel, "atomic_write") as save,
            self.assertRaisesRegex(RuntimeError, "failed the public HTTPS checks"),
        ):
            tunnel.switch("m2", candidate)
        self.assertEqual(start.call_args_list, [call("m2", candidate), call("m2", previous)])
        self.assertEqual(stop.call_args_list, [call("m2"), call("m2")])
        save.assert_not_called()
