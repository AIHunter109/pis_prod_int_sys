"""Pure-logic tests for scripts/install.py (no docker, no network).

Run from the repository root:
    .venv/bin/python -m pytest tests/ -q        (or: pis/.venv/bin/python -m pytest tests/ -q)
    python3 -m unittest discover -s tests -q
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import install  # noqa: E402


class ParseEnvTests(unittest.TestCase):
    def test_parses_keys_comments_and_blank_lines(self):
        text = (
            "# comment\n"
            "\n"
            "A=1\n"
            "  B = two  \n"
            "export C=3\n"
            "not-a-assignment\n"
        )
        self.assertEqual(
            install.parse_env(text), {"A": "1", "B": "two", "C": "3"}
        )

    def test_strips_surrounding_quotes_only(self):
        text = "A='plain'\nB=\"quoted\"\nC=un'quoted'd\nD=\n"
        self.assertEqual(
            install.parse_env(text),
            {"A": "plain", "B": "quoted", "C": "un'quoted'd", "D": ""},
        )

    def test_value_may_contain_equals(self):
        self.assertEqual(
            install.parse_env("URL=http://x/y?a=b#c"),
            {"URL": "http://x/y?a=b#c"},
        )


class WriteEnvFileTests(unittest.TestCase):
    def test_roundtrip_and_canonical_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            values = {
                "PIS_API_TOKEN": "tok",
                "POSTGRES_USER": "u",
                "POSTGRES_PASSWORD": "p",
                "CUSTOM_KEY": "z",
            }
            self.assertTrue(install.write_env_file(path, values, "# header"))
            self.assertEqual(install.read_env_file(path), values)
            text = path.read_text()
            self.assertLess(text.index("POSTGRES_USER"), text.index("CUSTOM_KEY"))
            self.assertTrue(text.startswith("# header"))

    def test_no_change_returns_false_and_keeps_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            values = {"POSTGRES_USER": "u"}
            install.write_env_file(path, values, "# header")
            before = path.read_text()
            self.assertFalse(install.write_env_file(path, values, "# header"))
            self.assertEqual(path.read_text(), before)

    def test_change_backs_up_previous_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            install.write_env_file(path, {"A": "1"}, "# header")
            changed = install.write_env_file(
                path, {"A": "2"}, "# header", stamp="20260101T000000Z"
            )
            self.assertTrue(changed)
            bak = Path(tmp) / ".env.bak.20260101T000000Z"
            self.assertEqual(install.read_env_file(bak), {"A": "1"})
            self.assertEqual(install.read_env_file(path), {"A": "2"})


class LoggerTests(unittest.TestCase):
    def test_redact_hides_secrets_in_console_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = install.Logger(Path(tmp) / "install.log", secrets=["s3cr3t"])
            log.log("password is s3cr3t now")
            content = (Path(tmp) / "install.log").read_text()
            self.assertNotIn("s3cr3t", content)
            self.assertIn("<redacted>", content)


class GenerateSecretsTests(unittest.TestCase):
    def test_fills_missing_and_preserves_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = install.Logger(Path(tmp) / "install.log")
            env = install.generate_secrets(
                {"POSTGRES_PASSWORD": "keep", "PIS_API_TOKEN": ""}, log
            )
            self.assertEqual(env["POSTGRES_PASSWORD"], "keep")
            self.assertTrue(env["PIS_API_TOKEN"])  # generated
            self.assertNotEqual(env["PIS_API_TOKEN"], "")

    def test_generated_values_are_url_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = install.Logger(Path(tmp) / "install.log")
            env = install.generate_secrets({}, log)
            for key in ("POSTGRES_PASSWORD", "PIS_API_TOKEN"):
                self.assertRegex(env[key], r"^[A-Za-z0-9_-]+$")


class ResolveCredentialsTests(unittest.TestCase):
    """resolve_credentials with docker probes monkeypatched."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = install.Logger(Path(self.tmp.name) / "install.log")
        self.root = Path(self.tmp.name)
        self._patches = {}
        for name in ("_container_state", "_volume_exists", "probe_database"):
            original = getattr(install, name)
            self._patches[name] = original
        # defaults for a neutral (fresh, unprobeable) environment
        install._container_state = lambda n: "missing"
        install._volume_exists = lambda n: False
        install.probe_database = lambda creds, dry_run=False: False

    def tearDown(self):
        for name, original in self._patches.items():
            setattr(install, name, original)
        self.tmp.cleanup()

    def test_running_db_adopts_first_authenticating_candidate(self):
        install._container_state = lambda n: "running"
        env = {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d"}
        probed = []

        def probe(creds, dry_run=False):
            probed.append(creds["POSTGRES_USER"])
            return creds["POSTGRES_USER"] == "postgresUser"

        install.probe_database = probe
        result = install.resolve_credentials(self.root, env, self.log)
        # merged (u) fails, defaults (postgresUser) succeed
        self.assertEqual(result["POSTGRES_USER"], "postgresUser")
        self.assertEqual(result["POSTGRES_PASSWORD"], "postgresPass")
        self.assertEqual(probed, ["u", "postgresUser"])

    def test_running_db_failure_raises(self):
        install._container_state = lambda n: "running"
        install.probe_database = lambda creds, dry_run=False: False
        with self.assertRaises(install.InstallerError):
            install.resolve_credentials(self.root, {}, self.log)

    def test_stopped_volume_keeps_configured_values_with_warning(self):
        install._container_state = lambda n: "exited"
        install._volume_exists = lambda n: True
        env = {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d"}
        result = install.resolve_credentials(self.root, env, self.log)
        self.assertEqual(result["POSTGRES_USER"], "u")
        self.assertIn("cannot verify credentials",
                      (Path(self.tmp.name) / "install.log").read_text())

    def test_fresh_install_keeps_merged_values(self):
        env = {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "p", "POSTGRES_DB": "d"}
        result = install.resolve_credentials(self.root, env, self.log)
        self.assertEqual(
            {k: result[k] for k in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")},
            env,
        )


class BuildEnvMergeTests(unittest.TestCase):
    """build_env merge priority: defaults < pis/.env < aps/.env < root .env."""

    def setUp(self):
        self._patches = {}
        for name in ("_container_state", "_volume_exists", "probe_database"):
            self._patches[name] = getattr(install, name)
        install._container_state = lambda n: "missing"
        install._volume_exists = lambda n: False
        install.probe_database = lambda creds, dry_run=False: False

    def tearDown(self):
        for name, original in self._patches.items():
            setattr(install, name, original)

    def test_priority_and_secret_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pis").mkdir()
            (root / "aps").mkdir()
            (root / "pis" / ".env").write_text(
                "POSTGRES_USER=pis_user\nPIS_API_TOKEN=pis_token\n"
            )
            (root / "aps" / ".env").write_text(
                "POSTGRES_USER=aps_user\nPOSTGRES_PASSWORD=aps_pass\n"
                "INCLUDE_CALENDARS=true\n"
            )
            (root / ".env").write_text("POSTGRES_DB=root_db\n")
            log = install.Logger(root / "install.log")

            env = install.build_env(root, log, dry_run=True)

            self.assertEqual(env["POSTGRES_USER"], "aps_user")   # aps beats pis
            self.assertEqual(env["POSTGRES_PASSWORD"], "aps_pass")
            self.assertEqual(env["POSTGRES_DB"], "root_db")      # root beats aps
            self.assertEqual(env["PIS_API_TOKEN"], "pis_token")  # preserved
            self.assertEqual(env["INCLUDE_CALENDARS"], "true")
            self.assertEqual(env["LOG_LEVEL"], "INFO")           # default
            self.assertTrue(env["PIS_API_TOKEN"])

    def test_missing_token_is_generated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = install.Logger(root / "install.log")
            env = install.build_env(root, log, dry_run=True)
            self.assertTrue(env["PIS_API_TOKEN"])
            self.assertNotEqual(env["PIS_API_TOKEN"], "")


class ComposeCommandTests(unittest.TestCase):
    def test_canonical_invocation(self):
        cmd = install.compose_command(Path("/repo"), "up", "-d")
        self.assertEqual(cmd[:2], ["docker", "compose"])
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "pis")
        self.assertIn("--env-file", cmd)
        self.assertEqual(cmd[cmd.index("--env-file") + 1], "/repo/.env")
        self.assertIn(str(install.COMPOSE_FILE), cmd)
        self.assertEqual(cmd[-2:], ["up", "-d"])


class ParseVersionTests(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(install.parse_version("v2.20"), (2, 20))
        self.assertEqual(install.parse_version("Docker Compose version v5.8.1"), (5, 8))
        self.assertEqual(install.parse_version("20.10"), (20, 10))
        self.assertIsNone(install.parse_version("no digits here"))


class ErpnextHelperTests(unittest.TestCase):
    def test_webhook_url_for(self):
        self.assertEqual(
            install.webhook_url_for("container", "comp_demo-bench-1", 8000),
            "http://comp_demo-bench-1:8000/api/method/pis_bridge.api.receive_snapshot",
        )

    def test_parse_generate_keys_output_dict_repr(self):
        out = "{'api_key': 'frappe', 'api_secret': 'abc123', 'extra': 1}"
        self.assertEqual(
            install.parse_generate_keys_output(out),
            {"api_key": "frappe", "api_secret": "abc123"},
        )

    def test_parse_generate_keys_output_json_and_noise(self):
        out = 'some log line\n{"api_key": "k1", "api_secret": "s1"}\n'
        self.assertEqual(
            install.parse_generate_keys_output(out),
            {"api_key": "k1", "api_secret": "s1"},
        )
        noisy = "Executing frappe.core...\n'api_key': 'k2', 'api_secret': 's2'\ndone"
        self.assertEqual(
            install.parse_generate_keys_output(noisy),
            {"api_key": "k2", "api_secret": "s2"},
        )

    def test_parse_generate_keys_output_garbage_raises(self):
        with self.assertRaises(install.InstallerError):
            install.parse_generate_keys_output(" totally not keys ")

    def test_classify_webhook_probe(self):
        c = install.classify_webhook_probe
        # Frappe: 403 for auth failure, 417 for validation errors
        self.assertEqual(c(403, 417), "ok")
        self.assertEqual(c(401, 400), "ok")
        self.assertEqual(c(401, 422), "ok")
        self.assertEqual(c(403, 403), "bad-token")
        self.assertEqual(c(403, 401), "bad-token")
        self.assertEqual(c(404, 404), "no-route")
        self.assertEqual(c(200, 200), "unexpected")
        self.assertEqual(c("ERR conn refused", "ERR conn refused"), "unreachable")

    def test_ensure_apps_txt(self):
        text, changed = install.ensure_apps_txt("frappe\nerpnext\n")
        self.assertTrue(changed)
        self.assertEqual(text.splitlines()[-1], "pis_bridge")
        text2, changed2 = install.ensure_apps_txt(text)
        self.assertFalse(changed2)
        self.assertEqual(text2, text)
        # substring must not count as present
        text3, changed3 = install.ensure_apps_txt("pis_bridge_extra\n")
        self.assertTrue(changed3)

    def test_merge_site_config(self):
        existing = {"db_name": "x", "pis_api_token": "old", "keep": 1}
        new, changed = install.merge_site_config(
            existing,
            {"pis_api_token": "new", "pis_api_base_url": "http://pis-backend:8000"},
        )
        self.assertEqual(sorted(changed), ["pis_api_base_url", "pis_api_token"])
        self.assertEqual(new["db_name"], "x")
        self.assertEqual(new["keep"], 1)
        # idempotent: same values -> no changes
        _, changed2 = install.merge_site_config(new, {"pis_api_token": "new"})
        self.assertEqual(changed2, [])


class CheckPortsTests(unittest.TestCase):
    def setUp(self):
        self._original = install.port_in_use_by_stack
        install.port_in_use_by_stack = lambda port: False

    def tearDown(self):
        install.port_in_use_by_stack = self._original

    def test_invalid_port_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = install.Logger(Path(tmp) / "install.log")
            with self.assertRaises(install.InstallerError):
                install.check_ports(Path(tmp), {"POSTGRES_PORT": "abc"}, log)

    def test_free_port_passes(self):
        # An ephemeral port that is certainly free.
        import socket
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = str(s.getsockname()[1])
        with tempfile.TemporaryDirectory() as tmp:
            log = install.Logger(Path(tmp) / "install.log")
            install.check_ports(
                Path(tmp),
                {"POSTGRES_PORT": port, "PIS_API_PORT": port, "APS_HTTP_PORT": port},
                log,
            )  # must not raise


class MesOeeHelperTests(unittest.TestCase):
    class _Args:
        def __init__(self, mes_base_url="", mes_shift_id=""):
            self.mes_base_url = mes_base_url
            self.mes_shift_id = mes_shift_id

    def test_oee_env_updates_flag_wins_and_is_normalized(self):
        env = {"MES_BASE_URL": "http://old:8000", "PIS_SHIFT_ID": "B"}
        updates = install.oee_env_updates(self._Args("http://new:8000/"), env)
        self.assertEqual(updates, {"MES_BASE_URL": "http://new:8000"})

    def test_oee_env_updates_empty_values_never_written(self):
        updates = install.oee_env_updates(self._Args("  ", "  "), {})
        self.assertEqual(updates, {})

    def test_oee_env_updates_shift_id_passthrough(self):
        updates = install.oee_env_updates(self._Args("", " N "), {})
        self.assertEqual(updates, {"PIS_SHIFT_ID": "N"})

    def test_summarize_oee_dry_run_events(self):
        events = '[{"resource_id": "WS-2"}, {"resource_id": "WS-1"}, ' \
                 '{"resource_id": "WS-1"}]'
        summary = install.summarize_oee_dry_run(events)
        self.assertIn("3 event(s)", summary)
        self.assertIn("WS-1, WS-2", summary)

    def test_summarize_oee_dry_run_notice_and_garbage(self):
        notice = "no calculable workstation OEE for 2026-12-27..2026-12-28\n"
        self.assertTrue(
            install.summarize_oee_dry_run(notice).startswith("no calculable")
        )
        self.assertEqual(install.summarize_oee_dry_run("  "), "empty output")
        long = "x" * 400
        self.assertEqual(len(install.summarize_oee_dry_run(long)), 160)

    def test_erpsim_status_reports_missing_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = install.erpsim_status(Path(tmp), "")
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(not ok for _, ok, _ in rows))

    def test_erpsim_status_files_present_home_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (install.ERPSIM_REL, install.ERPSIM_COMPOSE_REL):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# stub\n", encoding="utf-8")
            home = root / "erpsim-home"
            home.mkdir()
            rows = dict((label, ok) for label, ok, _ in
                        install.erpsim_status(root, str(home)))
            self.assertTrue(rows["simulator script"])
            self.assertTrue(rows["simulator compose"])
            self.assertTrue(rows["ERPSIM_HOME"])

    def test_secret_keys_include_mes_secret(self):
        self.assertIn("MES_API_SECRET", install.SECRET_KEYS)

    def test_redact_ignores_empty_secrets(self):
        # Regression: an unset secret in the list must not make replace("")
        # insert "<redacted>" between every character of the output.
        log = install.Logger(Path("/tmp/install-test.log"),
                             secrets=["", "s3cr3t"])
        self.assertEqual(log.redact("plain text"), "plain text")
        self.assertEqual(log.redact("has s3cr3t here"), "has <redacted> here")


class ApsSyncHelperTests(unittest.TestCase):
    def test_child_env_requires_mes_base_url(self):
        self.assertIsNone(install.aps_sync_child_env({}, base={}))

    def test_child_env_sets_aps_proxy_url_and_reuses_webhook_pair(self):
        env = {
            "MES_BASE_URL": "http://localhost:8000",
            "APS_HTTP_PORT": "8080",
            "ERPNEXT_WEBHOOK_TOKEN": "key:secret",
            "MES_TZ": "",
        }
        child = install.aps_sync_child_env(env, base={})
        self.assertEqual(child["MES_BASE_URL"], "http://localhost:8000")
        self.assertEqual(child["APS_BASE_URL"], "http://localhost:8080")
        self.assertEqual(child["MES_API_KEY"], "key")
        self.assertEqual(child["MES_API_SECRET"], "secret")
        self.assertNotIn("MES_TZ", child)

    def test_child_env_keeps_explicit_mes_credentials(self):
        env = {
            "MES_BASE_URL": "http://mes:8000",
            "MES_API_KEY": "k1",
            "MES_API_SECRET": "s1",
            "ERPNEXT_WEBHOOK_TOKEN": "other:pair",
            "MES_TZ": "Asia/Kuala_Lumpur",
        }
        child = install.aps_sync_child_env(env, base={})
        self.assertEqual(child["APS_BASE_URL"], "http://localhost:80")
        self.assertEqual(child["MES_API_KEY"], "k1")
        self.assertEqual(child["MES_API_SECRET"], "s1")
        self.assertEqual(child["MES_TZ"], "Asia/Kuala_Lumpur")

    def test_summarize_aps_sync_dry_run_counts(self):
        stdout = (
            "resources: 15 new | 0 changed | 0 unchanged\n"
            "items: 64 new | 0 changed | 0 unchanged\n"
            "work_orders: 0 new | 1 changed | 18 unchanged\n"
            "WARNING: WO-X: cancelled Work Order skipped\n"
        )
        summary = install.summarize_aps_sync_dry_run(stdout)
        self.assertEqual(
            summary,
            "resources 15 new/0 changed; items 64 new/0 changed; "
            "work_orders 0 new/1 changed",
        )

    def test_summarize_aps_sync_dry_run_empty_and_garbage(self):
        self.assertEqual(install.summarize_aps_sync_dry_run("  "), "empty output")
        self.assertEqual(install.summarize_aps_sync_dry_run("boom\nmore"), "boom")
        self.assertEqual(len(install.summarize_aps_sync_dry_run("x" * 400)), 160)


class RemoteErpnextTests(unittest.TestCase):
    """--remote-erpnext-url wiring (ERPNext on another device)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = install.Logger(Path(self.tmp.name) / "install.log")

    def args(self, **kw):
        base = dict(remote_erpnext_url="http://192.168.1.50:8000",
                    remote_erpnext_token="", remote_lan_ip=None)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_receiver_url_appends_path_and_strips_trailing_slash(self):
        self.assertEqual(
            install.remote_receiver_url("http://192.168.1.50:8000/"),
            "http://192.168.1.50:8000" + install.WEBHOOK_PATH,
        )

    def test_receiver_url_accepts_https_and_base_path(self):
        self.assertEqual(
            install.remote_receiver_url("  https://erp.example.com/frappe "),
            "https://erp.example.com/frappe" + install.WEBHOOK_PATH,
        )

    def test_receiver_url_rejects_empty_or_schemeless(self):
        for bad in ("", "   ", "192.168.1.50:8000", "ftp://erp:8000"):
            with self.assertRaises(install.InstallerError):
                install.remote_receiver_url(bad)

    def test_wire_sets_url_and_supplied_token(self):
        env = install.wire_remote_erpnext(
            self.args(remote_erpnext_token="k:s"), {}, self.log, dry_run=False)
        self.assertEqual(env["ERPNEXT_WEBHOOK_URL"],
                         "http://192.168.1.50:8000" + install.WEBHOOK_PATH)
        self.assertEqual(env["ERPNEXT_WEBHOOK_TOKEN"], "k:s")

    def test_wire_keeps_existing_token_when_none_supplied(self):
        env = install.wire_remote_erpnext(
            self.args(), {"ERPNEXT_WEBHOOK_TOKEN": "old:pair"},
            self.log, dry_run=False)
        self.assertEqual(env["ERPNEXT_WEBHOOK_TOKEN"], "old:pair")

    def test_wire_without_any_token_leaves_it_unset(self):
        env = install.wire_remote_erpnext(self.args(), {}, self.log,
                                          dry_run=False)
        self.assertNotIn("ERPNEXT_WEBHOOK_TOKEN", env)
        self.assertIn("ERPNEXT_WEBHOOK_URL", env)

    def test_wire_dry_run_does_not_raise_and_returns_env(self):
        env = install.wire_remote_erpnext(
            self.args(remote_erpnext_token="k:s"), {}, self.log, dry_run=True)
        self.assertEqual(env["ERPNEXT_WEBHOOK_URL"],
                         "http://192.168.1.50:8000" + install.WEBHOOK_PATH)

    def test_wiring_commands_contain_steps_and_no_secrets(self):
        text = install.remote_wiring_commands(
            {"PIS_API_PORT": "8001"},
            self.args(remote_erpnext_token="k:s", remote_lan_ip="10.0.0.7"))
        self.assertIn("http://10.0.0.7:8001", text)   # LAN override + port
        self.assertIn("install-app pis_bridge", text)
        self.assertIn("set-config pis_api_base_url", text)
        self.assertIn("set-config pis_api_token", text)
        self.assertIn("generate_keys", text)
        self.assertNotIn("k:s", text)                  # never echo the token

    def test_detect_lan_ip_never_raises(self):
        ip = install.detect_lan_ip()
        self.assertTrue(ip is None or isinstance(ip, str))


if __name__ == "__main__":
    unittest.main()
