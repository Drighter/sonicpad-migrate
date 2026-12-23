"""Unit and CLI tests for the Klipper-Backup GitHub add-on installer."""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sonicpad_migrate.cli import main
from sonicpad_migrate.klipper_backup import (
    INSTALL_MARKERS,
    VERIFY_MARKERS,
    KlipperBackupOptions,
    build_install_script,
    build_verify_script,
    install_klipper_backup,
    merge_update_manager_into_moonraker,
    parse_marked_output,
    parse_repo_spec,
    provision_github_repo_via_gh,
    render_filewatch_service,
    render_klipper_backup_env,
    render_on_boot_service,
)
from sonicpad_migrate.transport import SSHClient, SSHConfig, SSHResult


class TestKlipperBackup(unittest.TestCase):
    def test_parse_repo_spec_variants(self) -> None:
        self.assertEqual(parse_repo_spec("octocat/klipper-backup"), ("octocat", "klipper-backup"))
        self.assertEqual(
            parse_repo_spec("https://github.com/octocat/printer-cfg.git"),
            ("octocat", "printer-cfg"),
        )
        self.assertEqual(
            parse_repo_spec("git@github.com:octocat/printer-cfg.git"),
            ("octocat", "printer-cfg"),
        )
        self.assertEqual(parse_repo_spec("klipper-backup", "octocat"), ("octocat", "klipper-backup"))
        with self.assertRaises(ValueError):
            parse_repo_spec("")
        with self.assertRaises(ValueError):
            parse_repo_spec("a/b/c")

    def test_render_env_ssh_and_token_masking(self) -> None:
        ssh_opts = KlipperBackupOptions(
            host="192.168.1.60",
            auth_mode="ssh",
            backup_paths=["printer_data/config/*", "printer_data/database/*"],
            exclude_patterns=["printer_data/config/printer-*.cfg"],
            commit_username="SonicPad",
            commit_email="sonic@local",
        )
        env_ssh = render_klipper_backup_env(
            ssh_opts,
            github_username="octocat",
            github_repository="klipper-backup",
        )
        self.assertIn('git_protocol="ssh"', env_ssh)
        self.assertIn('github_username="octocat"', env_ssh)
        self.assertIn('github_repository="klipper-backup"', env_ssh)
        self.assertIn('"printer_data/config/*" \\', env_ssh)
        self.assertIn('"printer_data/config/printer-*.cfg" \\', env_ssh)
        self.assertIn('commit_username="SonicPad"', env_ssh)

        tok_opts = KlipperBackupOptions(
            host="192.168.1.60",
            auth_mode="token",
            github_token="ghp_supersecret12345",
        )
        env_real = render_klipper_backup_env(
            tok_opts,
            github_username="octocat",
            github_repository="klipper-backup",
            mask_token=False,
        )
        env_masked = render_klipper_backup_env(
            tok_opts,
            github_username="octocat",
            github_repository="klipper-backup",
            mask_token=True,
        )
        self.assertIn('git_protocol="https"', env_real)
        self.assertIn('github_token="ghp_supersecret12345"', env_real)
        self.assertNotIn("ghp_supersecret12345", env_masked)
        self.assertIn("REDACTED", env_masked)

    def test_render_systemd_units_and_moonraker_merge(self) -> None:
        fw_std = render_filewatch_service("sonic", use_network_manager=False)
        self.assertIn("User=sonic", fw_std)
        self.assertIn("After=network-online.target", fw_std)
        self.assertIn("utils/filewatch.sh", fw_std)

        ob_nm = render_on_boot_service("sonic", use_network_manager=True)
        self.assertIn("After=NetworkManager-wait-online.service", ob_nm)
        self.assertIn("Type=oneshot", ob_nm)

        base_mr = "[server]\nhost: 0.0.0.0\nport: 7125\n"
        updated, changed = merge_update_manager_into_moonraker(base_mr)
        self.assertTrue(changed)
        self.assertIn("[update_manager klipper-backup]", updated)
        # Idempotent second merge
        updated2, changed2 = merge_update_manager_into_moonraker(updated)
        self.assertFalse(changed2)
        self.assertEqual(updated2, updated)

    def test_scripts_have_balanced_unique_markers(self) -> None:
        opts = KlipperBackupOptions(host="192.168.1.60")
        env = render_klipper_backup_env(opts, github_username="dan", github_repository="klipper-backup")
        install_sh = build_install_script(opts, env_content=env)
        install_lines = [line.strip() for line in install_sh.splitlines()]
        for marker in INSTALL_MARKERS:
            self.assertEqual(install_lines.count(f"emit {marker}"), 1, marker)
            self.assertEqual(install_lines.count(f"end_emit {marker}"), 1, marker)
        self.assertIn("inotify-tools", install_sh)
        self.assertIn("jq", install_sh)
        self.assertIn("rsync", install_sh)
        self.assertIn("klipper_backup_ed25519", install_sh)

        verify_sh = build_verify_script(opts)
        verify_lines = [line.strip() for line in verify_sh.splitlines()]
        for marker in VERIFY_MARKERS:
            self.assertEqual(verify_lines.count(f"emit {marker}"), 1, marker)
            self.assertEqual(verify_lines.count(f"end_emit {marker}"), 1, marker)
        self.assertIn("GIT_TERMINAL_PROMPT=0", verify_sh)
        self.assertIn("</dev/null", verify_sh)
        self.assertIn("MISSING_RT", verify_sh)

    def test_provision_github_repo_via_gh_create_and_deploy_key(self) -> None:
        calls: list[list[str]] = []

        def _fake_runner(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1:3] == ["repo", "view"]:
                return subprocess.CompletedProcess(cmd, 1, "", "not found")
            if cmd[1:3] == ["repo", "create"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/octocat/klipper-backup\n", "")
            if cmd[1:4] == ["repo", "deploy-key", "list"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1:4] == ["repo", "deploy-key", "add"]:
                self.assertIn("--allow-write", cmd)
                self.assertIn("ssh-ed25519 AAAAC3NzaTest", kwargs.get("input", ""))
                return subprocess.CompletedProcess(cmd, 0, "added\n", "")
            raise AssertionError(f"Unexpected gh call: {cmd}")

        repo_ok, key_ok, msgs = provision_github_repo_via_gh(
            "octocat",
            "klipper-backup",
            private=True,
            create_if_missing=True,
            public_key="ssh-ed25519 AAAAC3NzaTest klipper-backup@sonicpad",
            gh_binary="gh",
            runner=_fake_runner,
        )
        self.assertTrue(repo_ok)
        self.assertTrue(key_ok)
        self.assertTrue(any("--private" in c for c in calls))
        self.assertTrue(any("Added read/write SSH deploy key" in m for m in msgs))

    def test_provision_github_repo_via_gh_respects_no_create(self) -> None:
        def _fake_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "not found")

        repo_ok, key_ok, msgs = provision_github_repo_via_gh(
            "octocat",
            "missing-repo",
            create_if_missing=False,
            public_key="ssh-ed25519 AAAAC3NzaTest",
            gh_binary="gh",
            runner=_fake_runner,
        )
        self.assertFalse(repo_ok)
        self.assertFalse(key_ok)
        self.assertTrue(any("--no-create-repo" in m for m in msgs))

    def test_install_klipper_backup_end_to_end_ssh_and_filewatch(self) -> None:
        scripts_run: list[str] = []

        class _StubSSH(SSHClient):
            def run_script(self, posix_script: str, *, timeout: int | None = 180, check: bool = True) -> SSHResult:
                scripts_run.append(posix_script)
                if len(scripts_run) == 1:
                    out = (
                        "===SP_KB_BEGIN_PUBKEY===\n"
                        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestKey klipper-backup@sonicpad\n"
                        "===SP_KB_END_PUBKEY===\n"
                        "===SP_KB_BEGIN_SUDO_OK===\nyes\n===SP_KB_END_SUDO_OK===\n"
                        "===SP_KB_BEGIN_NET_MANAGER===\nno\n===SP_KB_END_NET_MANAGER===\n"
                        "===SP_KB_BEGIN_MISSING_DEPS===\n\n===SP_KB_END_MISSING_DEPS===\n"
                        "===SP_KB_BEGIN_FILEWATCH_STATUS===\nenabled\n===SP_KB_END_FILEWATCH_STATUS===\n"
                        "===SP_KB_BEGIN_ON_BOOT_STATUS===\ndisabled\n===SP_KB_END_ON_BOOT_STATUS===\n"
                        "===SP_KB_BEGIN_MOONRAKER_UPDATED===\nno\n===SP_KB_END_MOONRAKER_UPDATED===\n"
                        "===SP_KB_BEGIN_MACRO_WRITTEN===\nno\n===SP_KB_END_MACRO_WRITTEN===\n"
                        "===SP_KB_BEGIN_HELPER_PATH===\n\n===SP_KB_END_HELPER_PATH===\n"
                    )
                    return SSHResult(0, out.encode("utf-8"), b"")
                out2 = (
                    "===SP_KB_BEGIN_SSH_TEST===\nok\n===SP_KB_END_SSH_TEST===\n"
                    "===SP_KB_BEGIN_BACKUP_EXIT===\n0\n===SP_KB_END_BACKUP_EXIT===\n"
                    "===SP_KB_BEGIN_BACKUP_OUTPUT===\nPushed backup commit\n===SP_KB_END_BACKUP_OUTPUT===\n"
                    "===SP_KB_BEGIN_FILEWATCH_ACTIVE===\nactive\n===SP_KB_END_FILEWATCH_ACTIVE===\n"
                )
                return SSHResult(0, out2.encode("utf-8"), b"")

        stub_ssh = _StubSSH(SSHConfig(host="192.168.1.60", user="sonic"))
        opts = KlipperBackupOptions(
            host="192.168.1.60",
            ssh_user="sonic",
            repo="octocat/klipper-backup",
            auth_mode="ssh",
            enable_filewatch=True,
            interactive=False,
        )

        with mock.patch(
            "sonicpad_migrate.klipper_backup.provision_github_repo_via_gh",
            return_value=(True, True, ["Created empty private GitHub repository 'octocat/klipper-backup'."]),
        ) as mocked_gh:
            res = install_klipper_backup(opts, ssh_client=stub_ssh, log=lambda _: None)

        mocked_gh.assert_called_once()
        self.assertEqual(len(scripts_run), 2)
        self.assertTrue(res.repo_provisioned)
        self.assertTrue(res.deploy_key_added)
        self.assertTrue(res.filewatch_enabled)
        self.assertTrue(res.filewatch_active)
        self.assertTrue(res.initial_backup_ok)
        self.assertEqual(res.warnings, [])

    def test_cli_klipper_backup_dry_run(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(
                [
                    "klipper-backup",
                    "--host",
                    "192.168.1.60",
                    "--repo",
                    "octocat/klipper-backup",
                    "--auth-mode",
                    "ssh",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("Klipper-Backup Summary", out)
        self.assertIn("octocat/klipper-backup", out)
        self.assertIn('git_protocol="ssh"', out)
        self.assertIn("klipper-backup-filewatch.service", out)

    def test_parse_marked_output_handles_crlf(self) -> None:
        raw = "===SP_KB_BEGIN_PUBKEY===\r\nssh-ed25519 AAAA\r\n===SP_KB_END_PUBKEY===\r\n"
        parsed = parse_marked_output(raw, ("PUBKEY",))
        self.assertEqual(parsed["PUBKEY"], "ssh-ed25519 AAAA")


if __name__ == "__main__":
    unittest.main()
