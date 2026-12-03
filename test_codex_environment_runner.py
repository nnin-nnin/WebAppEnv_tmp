#!/usr/bin/env python3

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_environment_runner as runner
from codex_environment_runner import (
    DASHSCOPE_CODEX_CONFIGS,
    DASHSCOPE_DEFAULT_MODEL,
    DEFAULT_ADMIN_PASSWORD,
    RunnerError,
    TokenUsage,
    UsageCollector,
    build_command,
    compute_billing_tokens,
    extract_main_prompt,
    find_free_port,
    format_deployment_summary,
    is_port_available,
    load_codex_config_summary,
    make_parser,
    parse_repository_url,
    print_deployment_summary,
    redact_secrets,
    render_prompt,
    resolve_run_inputs,
    resolved_model_provider,
    run,
    run_check,
)


REPO_ROOT = Path(__file__).resolve().parent


class TokenUsageTests(unittest.TestCase):
    def test_turn_completed_usage_with_cache_write_is_recorded(self):
        collector = UsageCollector()
        collector.consume(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 25},
                    "cache_write_input_tokens": 15,
                    "output_tokens": 40,
                    "output_tokens_details": {"reasoning_tokens": 10},
                    "total_tokens": 140,
                },
            }
        )

        usage, source = collector.final_usage()
        self.assertEqual(source, "turn.completed")
        self.assertEqual(
            usage.as_dict(),
            {
                "input_tokens": 100,
                "cached_input_tokens": 25,
                "cache_write_input_tokens": 15,
                "output_tokens": 40,
                "reasoning_output_tokens": 10,
                "total_tokens": 140,
            },
        )

    def test_legacy_token_count_uses_latest_total(self):
        collector = UsageCollector()
        collector.consume(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 200,
                            "cache_creation_input_tokens": 30,
                            "output_tokens": 50,
                            "total_tokens": 250,
                        }
                    },
                },
            }
        )

        usage, source = collector.final_usage()
        self.assertEqual(source, "event_msg.token_count.total_token_usage")
        self.assertEqual(usage.total_tokens, 250)
        self.assertEqual(usage.cache_write_input_tokens, 30)


class PromptTests(unittest.TestCase):
    def test_prompt_placeholders_are_replaced(self):
        rendered = render_prompt(
            "[APPLICATION] [VERSION] [ADMIN_USERNAME] [ADMIN_PASSWORD] [APP_DIR] [application] [version]",
            {
                "application": "SuperMarket",
                "version": "ef4f8ef",
                "source_repository": "repo",
                "commit": "abc",
                "image_name": "yorem/supermarket",
                "host_port": "19400",
                "admin_username": "admin",
                "admin_password": "secret",
            },
        )
        self.assertEqual(
            rendered,
            "SuperMarket ef4f8ef admin secret supermarket_ef4f8ef supermarket ef4f8ef",
        )

    def test_extract_main_prompt_handles_nested_indented_fence_and_strips_tail(self):
        pragmatic_text = (REPO_ROOT / "prompts/deploy-pragmatic.md").read_text(encoding="utf-8")
        extracted = extract_main_prompt(pragmatic_text)
        self.assertIn("`[APP_DIR]/deployment_info.json`", extracted)
        self.assertIn("```json", extracted)
        self.assertNotIn("## 最终验收提示词", extracted)
        self.assertNotIn("请对 `[APP_DIR]` 的部署结果进行快速真机复核", extracted)

    def test_all_three_preset_modes_render_cleanly(self):
        for mode in ("pragmatic", "all-in-one", "compose"):
            parser = make_parser(REPO_ROOT)
            args = parser.parse_args(
                [
                    "--mode",
                    mode,
                    "--application",
                    "SuperMarket",
                    "--source-repository",
                    "https://github.com/ZongXR/SuperMarket",
                    "--host-port",
                    "19400",
                    "--admin-password",
                    "TestSecret!123",
                    "--validate-only",
                ]
            )
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = run(args, REPO_ROOT)
            self.assertEqual(rc, 0, msg=f"mode={mode} failed")
            out = stdout.getvalue()
            self.assertIn("Validation passed", out)
            self.assertIn("yorem/supermarket:default", out)
            self.assertIn("--skip-git-repo-check", out)
            self.assertNotIn("TestSecret!123", out)


class CommandAndConfigTests(unittest.TestCase):
    def test_codex_config_and_model_provider_placed_before_exec(self):
        parser = make_parser(REPO_ROOT)
        args = parser.parse_args(
            [
                "--application",
                "SuperMarket",
                "--source-repository",
                "https://github.com/ZongXR/SuperMarket",
                "--host-port",
                "19400",
                "--model-provider",
                "custom",
                "-c",
                'model_reasoning_effort="medium"',
                "--approval",
                "never",
                "--sandbox",
                "danger-full-access",
            ]
        )
        self.assertEqual(args.version, "default")
        self.assertEqual(args.commit, "HEAD")
        self.assertIsNone(args.image_name)

        cmd = build_command(args, REPO_ROOT, REPO_ROOT / "runs/last.md")
        exec_idx = cmd.index("exec")
        approval_idx = cmd.index("--ask-for-approval")
        self.assertLess(approval_idx, exec_idx)
        self.assertEqual(
            cmd[1:5], ["-c", 'model_provider="custom"', "-c", 'model_reasoning_effort="medium"']
        )
        self.assertEqual(cmd[approval_idx + 1], "never")
        self.assertIn("--skip-git-repo-check", cmd[exec_idx:])
        self.assertEqual(cmd[-1], "-")

    def test_dashscope_preset_emits_six_configs_and_defaults_model(self):
        parser = make_parser(REPO_ROOT)
        args = parser.parse_args(
            [
                "--application",
                "SuperMarket",
                "--source-repository",
                "https://github.com/ZongXR/SuperMarket",
                "--host-port",
                "19400",
                "--model-provider",
                "dashscope",
            ]
        )
        cmd = build_command(args, REPO_ROOT, REPO_ROOT / "runs/last.md")
        exec_idx = cmd.index("exec")
        for cfg in DASHSCOPE_CODEX_CONFIGS:
            idx = cmd.index(cfg)
            self.assertLess(idx, exec_idx)
            self.assertEqual(cmd[idx - 1], "-c")
        model_idx = cmd.index("--model")
        self.assertGreater(model_idx, exec_idx)
        self.assertEqual(cmd[model_idx + 1], DASHSCOPE_DEFAULT_MODEL)

        args_custom_model = parser.parse_args(
            [
                "--application",
                "SuperMarket",
                "--source-repository",
                "https://github.com/ZongXR/SuperMarket",
                "--host-port",
                "19400",
                "--model-provider",
                "dashscope",
                "--model",
                "qwen3.8-flash",
            ]
        )
        cmd2 = build_command(args_custom_model, REPO_ROOT, REPO_ROOT / "runs/last.md")
        self.assertEqual(cmd2[cmd2.index("--model") + 1], "qwen3.8-flash")


class StreamingAndRedactionTests(unittest.TestCase):
    def test_redact_secrets_masks_plain_and_json_escaped(self):
        secret = 'P@ss"word\\123!'
        payload = json.dumps({"pw": secret}) + f" raw={secret}"
        masked = redact_secrets(payload, [secret])
        self.assertNotIn(secret, masked)
        self.assertNotIn('P@ss\\"word\\\\123!', masked)
        self.assertIn("[REDACTED]", masked)

    def test_live_streaming_progress_redaction_and_usage_record(self):
        secret = "UltraSecretAdminPass!99"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_codex = tmp_path / "fake_codex.py"
            fake_codex.write_text(
                f"""#!{sys.executable}
import json, pathlib, sys
args = sys.argv[1:]
last_msg = None
if "--output-last-message" in args:
    last_msg = pathlib.Path(args[args.index("--output-last-message") + 1])
_ = sys.stdin.read()
events = [
    {{"type": "thread.started", "thread_id": "thr_test_1"}},
    {{"type": "item.started", "item": {{"type": "command_execution", "command": "echo {secret}"}}}},
    {{"type": "item.completed", "item": {{"type": "command_execution", "command": "echo {secret}", "exit_code": 0}}}},
    {{"type": "item.completed", "item": {{"type": "agent_message", "text": "Configured admin with {secret}"}}}},
    {{"type": "turn.completed", "usage": {{"input_tokens": 500, "cached_input_tokens": 120, "cache_write_input_tokens": 45, "output_tokens": 80, "reasoning_output_tokens": 20, "total_tokens": 580}}}},
]
for ev in events:
    print(json.dumps(ev), flush=True)
if last_msg is not None:
    last_msg.write_text("Done with password {secret}\\n", encoding="utf-8")
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            record_dir = tmp_path / "runs"
            parser = make_parser(REPO_ROOT)
            args = parser.parse_args(
                [
                    "--application",
                    "SuperMarket",
                    "--version",
                    "ef4f8ef",
                    "--source-repository",
                    "https://github.com/ZongXR/SuperMarket",
                    "--commit",
                    "ef4f8ef",
                    "--host-port",
                    "19400",
                    "--admin-password",
                    secret,
                    "--codex-bin",
                    str(fake_codex),
                    "--record-dir",
                    str(record_dir),
                    "--workdir",
                    str(tmp_path),
                    "--model-provider",
                    "dashscope",
                ]
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = run(args, REPO_ROOT)

            self.assertEqual(rc, 0)
            out_text = stdout.getvalue()
            err_text = stderr.getvalue()
            self.assertNotIn(secret, out_text)
            self.assertNotIn(secret, err_text)
            self.assertIn("thread started (thr_test_1)", err_text)
            self.assertIn("turn #1 completed", err_text)
            self.assertIn("cache_write=45", err_text)

            records = list(record_dir.glob("*.json"))
            self.assertEqual(len(records), 1)
            rec = json.loads(records[0].read_text(encoding="utf-8"))
            self.assertEqual(rec["status"], "succeeded")
            self.assertEqual(rec["parameters"]["model"], DASHSCOPE_DEFAULT_MODEL)
            self.assertEqual(rec["token_usage"]["cache_write_input_tokens"], 45)
            self.assertEqual(rec["token_usage"]["cached_input_tokens"], 120)
            self.assertEqual(rec["token_usage"]["reasoning_output_tokens"], 20)
            self.assertEqual(rec["token_usage"]["total_tokens"], 580)
            self.assertNotIn(secret, records[0].read_text(encoding="utf-8"))

            events_text = Path(rec["artifacts"]["events_log"]).read_text(encoding="utf-8")
            self.assertNotIn(secret, events_text)
            self.assertIn("[REDACTED]", events_text)

            last_msg_text = Path(rec["artifacts"]["last_message"]).read_text(encoding="utf-8")
            self.assertNotIn(secret, last_msg_text)
            self.assertIn("[REDACTED]", last_msg_text)


class CheckTests(unittest.TestCase):
    def test_codex_config_summary_and_check_never_leak_secrets(self):
        fake_token = "sk-do-not-ever-print-this-secret-token"
        fake_dashscope = "sk-dashscope-secret-value-never-print"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                f'''model = "gpt-6.1-sol"
model_provider = "overdrive"

[model_providers.custom]
name = "Hi-Code"
base_url = "https://api.hi-code.cc"
requires_openai_auth = false
experimental_bearer_token = "{fake_token}"
''',
                encoding="utf-8",
            )
            summary = load_codex_config_summary(cfg_path)
            self.assertEqual(summary["model"], "gpt-6.1-sol")
            self.assertEqual(summary["model_provider"], "overdrive")
            self.assertIn("custom", summary["providers"])
            self.assertIs(summary["providers"]["custom"]["requires_openai_auth"], False)
            self.assertTrue(summary["providers"]["custom"]["has_credentials"])
            self.assertNotIn(fake_token, json.dumps(summary))

            def fake_subprocess_run(cmd, **_kwargs):
                if Path(cmd[0]).name == "codex":
                    return mock.Mock(returncode=0, stdout="codex-cli 0.171.0\n", stderr="")
                if Path(cmd[0]).name == "docker":
                    return mock.Mock(returncode=0, stdout="27.0.0 (linux/aarch64)\n", stderr="")
                return mock.Mock(returncode=1, stdout="", stderr="")

            parser = make_parser(REPO_ROOT)

            # Check custom provider
            args_custom = parser.parse_args(["--check", "-c", 'model_provider="custom"'])
            out_custom = io.StringIO()
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}, clear=False), \
                mock.patch.object(runner.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run), \
                contextlib.redirect_stdout(out_custom):
                rc1 = run_check(args_custom, REPO_ROOT)
            self.assertEqual(rc1, 0, msg=out_custom.getvalue())
            self.assertIn("[OK]   auth: custom provider 'custom' configured", out_custom.getvalue())
            self.assertNotIn(fake_token, out_custom.getvalue())

            # Check dashscope preset
            args_ds = parser.parse_args(["--check", "--model-provider", "dashscope"])
            out_ds = io.StringIO()
            with mock.patch.dict(
                os.environ,
                {"CODEX_HOME": tmp, "DASHSCOPE_API_KEY": fake_dashscope},
                clear=False,
            ), \
                mock.patch.object(runner.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run), \
                contextlib.redirect_stdout(out_ds):
                rc2 = run_check(args_ds, REPO_ROOT)
            self.assertEqual(rc2, 0, msg=out_ds.getvalue())
            self.assertIn("[OK]   auth: built-in dashscope preset ready", out_ds.getvalue())
            self.assertNotIn(fake_dashscope, out_ds.getvalue())
            self.assertNotIn(fake_token, out_ds.getvalue())


class UrlParsingAndSmartDefaultsTests(unittest.TestCase):
    def test_parse_repository_url_variants(self):
        cases = [
            (
                "https://github.com/ZongXR/SuperMarket",
                "https://github.com/ZongXR/SuperMarket",
                "SuperMarket",
                None,
            ),
            (
                "https://github.com/ZongXR/SuperMarket/",
                "https://github.com/ZongXR/SuperMarket",
                "SuperMarket",
                None,
            ),
            (
                "https://github.com/ZongXR/SuperMarket.git",
                "https://github.com/ZongXR/SuperMarket.git",
                "SuperMarket",
                None,
            ),
            (
                "https://github.com/ZongXR/SuperMarket.git/",
                "https://github.com/ZongXR/SuperMarket.git",
                "SuperMarket",
                None,
            ),
            (
                "https://github.com/ZongXR/SuperMarket/tree/ef4f8ef",
                "https://github.com/ZongXR/SuperMarket",
                "SuperMarket",
                "ef4f8ef",
            ),
            (
                "https://github.com/ZongXR/SuperMarket/tree/release/v1.2/",
                "https://github.com/ZongXR/SuperMarket",
                "SuperMarket",
                "release/v1.2",
            ),
            (
                "https://github.com/ZongXR/SuperMarket/commit/abc1234",
                "https://github.com/ZongXR/SuperMarket",
                "SuperMarket",
                "abc1234",
            ),
            (
                "https://gitlab.com/org/sub/my-web-app/-/tree/main",
                "https://gitlab.com/org/sub/my-web-app",
                "my-web-app",
                "main",
            ),
            (
                "git@github.com:ZongXR/SuperMarket.git",
                "git@github.com:ZongXR/SuperMarket.git",
                "SuperMarket",
                None,
            ),
        ]
        for raw, expected_url, expected_app, expected_ref in cases:
            with self.subTest(raw=raw):
                parsed = parse_repository_url(raw)
                self.assertEqual(parsed["source_repository"], expected_url)
                self.assertEqual(parsed["application"], expected_app)
                self.assertEqual(parsed["ref"], expected_ref)

    def test_positional_url_and_tree_ref_inference(self):
        parser = make_parser(REPO_ROOT)
        args = parser.parse_args(["https://github.com/ZongXR/SuperMarket/tree/ef4f8ef"])
        resolved = resolve_run_inputs(args, REPO_ROOT)
        self.assertEqual(resolved["application"], "SuperMarket")
        self.assertEqual(resolved["source_repository"], "https://github.com/ZongXR/SuperMarket")
        self.assertEqual(resolved["version"], "ef4f8ef")
        self.assertEqual(resolved["commit"], "ef4f8ef")
        self.assertEqual(resolved["app_dir"], "supermarket_ef4f8ef")
        self.assertTrue(resolved["port_auto_selected"])
        self.assertGreaterEqual(resolved["port_num"], runner.DEFAULT_HOST_PORT_START)
        self.assertLessEqual(resolved["port_num"], runner.DEFAULT_HOST_PORT_END)
        self.assertEqual(resolved["workdir"], REPO_ROOT)
        self.assertEqual(resolved["args"].sandbox, "danger-full-access")
        self.assertEqual(resolved["args"].approval, "never")
        self.assertEqual(resolved["args"].admin_username, "admin")

    def test_explicit_version_and_commit_override_tree_ref(self):
        parser = make_parser(REPO_ROOT)
        args = parser.parse_args(
            [
                "https://github.com/ZongXR/SuperMarket/tree/ef4f8ef",
                "--version",
                "default",
                "--commit",
                "main",
                "-p",
                "19455",
            ]
        )
        resolved = resolve_run_inputs(args, REPO_ROOT)
        self.assertEqual(resolved["version"], "default")
        self.assertEqual(resolved["commit"], "main")
        self.assertEqual(resolved["port_num"], 19455)
        self.assertFalse(resolved["port_auto_selected"])

    def test_port_aliases_and_conflicting_urls(self):
        parser = make_parser(REPO_ROOT)
        args_port = parser.parse_args(["https://github.com/ZongXR/SuperMarket", "--port", "19488"])
        self.assertEqual(resolve_run_inputs(args_port, REPO_ROOT)["port_num"], 19488)

        args_conflict = parser.parse_args(
            [
                "https://github.com/ZongXR/SuperMarket",
                "--source-repository",
                "https://github.com/other/repo",
            ]
        )
        with self.assertRaises(RunnerError):
            resolve_run_inputs(args_conflict, REPO_ROOT)

        args_missing = parser.parse_args([])
        with self.assertRaises(RunnerError):
            resolve_run_inputs(args_missing, REPO_ROOT)

    def test_find_free_port_skips_occupied_port(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            occupied_port = listener.getsockname()[1]
            self.assertFalse(is_port_available(occupied_port))
            picked = find_free_port(start=occupied_port, end=occupied_port + 25)
            self.assertNotEqual(picked, occupied_port)
            self.assertGreater(picked, occupied_port)
            self.assertTrue(is_port_available(picked))
        finally:
            listener.close()

    def test_default_password_fallback_and_env_precedence(self):
        parser = make_parser(REPO_ROOT)
        args = parser.parse_args(["https://github.com/ZongXR/SuperMarket"])

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_ADMIN_PASSWORD", None)
            self.assertEqual(runner.require_admin_password(args), DEFAULT_ADMIN_PASSWORD)

        with mock.patch.dict(os.environ, {"CODEX_ADMIN_PASSWORD": "EnvPass!456"}, clear=False):
            self.assertEqual(runner.require_admin_password(args), "EnvPass!456")

        args_explicit = parser.parse_args(
            ["https://github.com/ZongXR/SuperMarket", "--admin-password", "FlagPass!789"]
        )
        with mock.patch.dict(os.environ, {"CODEX_ADMIN_PASSWORD": "EnvPass!456"}, clear=False):
            self.assertEqual(runner.require_admin_password(args_explicit), "FlagPass!789")

    def test_model_provider_auto_defaults_to_dashscope_when_key_set(self):
        parser = make_parser(REPO_ROOT)

        args_plain = parser.parse_args(["https://github.com/ZongXR/SuperMarket"])
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test-fake"}, clear=False):
            os.environ.pop("CODEX_MODEL_PROVIDER", None)
            os.environ.pop("CODEX_MODEL", None)
            self.assertEqual(resolved_model_provider(args_plain), "dashscope")
            self.assertEqual(runner.effective_model(args_plain), DASHSCOPE_DEFAULT_MODEL)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DASHSCOPE_API_KEY", None)
            os.environ.pop("CODEX_MODEL_PROVIDER", None)
            os.environ.pop("CODEX_MODEL", None)
            self.assertIsNone(resolved_model_provider(args_plain))
            self.assertIsNone(runner.effective_model(args_plain))

        args_custom_cfg = parser.parse_args(
            ["https://github.com/ZongXR/SuperMarket", "-c", 'model_provider="custom"']
        )
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test-fake"}, clear=False):
            os.environ.pop("CODEX_MODEL_PROVIDER", None)
            self.assertIsNone(resolved_model_provider(args_custom_cfg))
            self.assertEqual(runner.resolve_codex_configs(args_custom_cfg), ['model_provider="custom"'])


class SummaryAndJsonOutputTests(unittest.TestCase):
    def test_format_and_print_deployment_summary(self):
        info = {
            "application": "SuperMarket",
            "version": "ef4f8ef",
            "status": "running",
            "deployment_method": "prebuilt_image",
            "base_url": "http://127.0.0.1:19400/",
            "host_port": 19400,
            "auth_required": True,
            "login_url": "http://127.0.0.1:19400/login.html",
            "accounts": [{"username": "admin", "password": "AdminPass123!", "role": "admin"}],
            "start_command": "cd /app && docker compose up -d",
            "stop_command": "cd /app && docker compose stop",
            "verification": {"http_ok": True, "browser_verified": True, "login_verified": True},
        }
        usage = TokenUsage(
            input_tokens=18018927,
            cached_input_tokens=17728128,
            output_tokens=81855,
            reasoning_output_tokens=30940,
            total_tokens=18100782,
        )
        self.assertEqual(compute_billing_tokens(usage), 372654)

        summary = format_deployment_summary(
            info,
            output_dir="/tmp/supermarket_ef4f8ef",
            duration_seconds=1218.633,
            token_usage=usage,
            record_file="/tmp/runs/run.json",
            event_log="/tmp/runs/run.events.log",
        )
        self.assertIn("SuperMarket (ef4f8ef)", summary)
        self.assertIn("running", summary)
        self.assertIn("prebuilt_image", summary)
        self.assertIn("http://127.0.0.1:19400/", summary)
        self.assertIn("http://127.0.0.1:19400/login.html", summary)
        self.assertIn("[admin] username=admin  password=AdminPass123!", summary)
        self.assertIn("cd /app && docker compose up -d", summary)
        self.assertIn("cd /app && docker compose stop", summary)
        self.assertIn("/tmp/supermarket_ef4f8ef", summary)
        self.assertIn("1218.6s (20m 19s)", summary)
        self.assertIn("billing=372,654 | total=18,100,782", summary)

        buf = io.StringIO()
        printed = print_deployment_summary(info, file=buf)
        self.assertEqual(buf.getvalue().strip(), printed)

    def test_one_command_run_prints_summary_and_redacts_default_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_codex = tmp_path / "fake_codex.py"
            fake_codex.write_text(
                f"""#!{sys.executable}
import json, pathlib, sys
prompt = sys.stdin.read()
app_dir = pathlib.Path.cwd() / "supermarket_default"
app_dir.mkdir(parents=True, exist_ok=True)
info = {{
    "application": "SuperMarket",
    "version": "default",
    "status": "running",
    "deployment_method": "prebuilt_image",
    "base_url": "http://127.0.0.1:19499/",
    "host_port": 19499,
    "auth_required": True,
    "login_url": "http://127.0.0.1:19499/login",
    "accounts": [{{"username": "admin", "password": "{DEFAULT_ADMIN_PASSWORD}", "role": "admin"}}],
    "start_command": "docker compose up -d",
    "stop_command": "docker compose stop",
}}
(app_dir / "deployment_info.json").write_text(json.dumps(info), encoding="utf-8")
events = [
    {{"type": "thread.started", "thread_id": "thr_one_cmd"}},
    {{"type": "item.completed", "item": {{"type": "command_execution", "command": "init {DEFAULT_ADMIN_PASSWORD}", "exit_code": 0}}}},
    {{"type": "turn.completed", "usage": {{"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 100, "total_tokens": 1100}}}},
]
for ev in events:
    print(json.dumps(ev), flush=True)
""",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            record_dir = tmp_path / "runs"
            parser = make_parser(REPO_ROOT)
            args = parser.parse_args(
                [
                    "https://github.com/ZongXR/SuperMarket",
                    "--codex-bin",
                    str(fake_codex),
                    "--workdir",
                    str(tmp_path),
                    "--record-dir",
                    str(record_dir),
                ]
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CODEX_ADMIN_PASSWORD", None)
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    rc = run(args, REPO_ROOT)

            self.assertEqual(rc, 0)
            out_text = stdout.getvalue()
            err_text = stderr.getvalue()

            # Summary displays live deployment_info.json details including credentials
            self.assertIn("Deployment Summary", out_text)
            self.assertIn("http://127.0.0.1:19499/", out_text)
            self.assertIn("http://127.0.0.1:19499/login", out_text)
            self.assertIn(f"[admin] username=admin  password={DEFAULT_ADMIN_PASSWORD}", out_text)
            self.assertIn("docker compose up -d", out_text)
            self.assertIn("billing=300 | total=1,100", out_text)

            # Default password is STILL redacted from stderr, .events.log, and .json run record
            self.assertNotIn(DEFAULT_ADMIN_PASSWORD, err_text)
            records = list(record_dir.glob("*.json"))
            self.assertEqual(len(records), 1)
            rec_raw = records[0].read_text(encoding="utf-8")
            self.assertNotIn(DEFAULT_ADMIN_PASSWORD, rec_raw)
            rec = json.loads(rec_raw)
            self.assertEqual(rec["token_usage"]["billing_tokens"], 300)
            events_raw = Path(rec["artifacts"]["events_log"]).read_text(encoding="utf-8")
            self.assertNotIn(DEFAULT_ADMIN_PASSWORD, events_raw)
            self.assertIn("[REDACTED]", events_raw)

            # Test --json mode on a second run
            args_json = parser.parse_args(
                [
                    "https://github.com/ZongXR/SuperMarket",
                    "--json",
                    "--codex-bin",
                    str(fake_codex),
                    "--workdir",
                    str(tmp_path),
                    "--record-dir",
                    str(record_dir),
                ]
            )
            stdout_json = io.StringIO()
            stderr_json = io.StringIO()
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("CODEX_ADMIN_PASSWORD", None)
                with contextlib.redirect_stdout(stdout_json), contextlib.redirect_stderr(stderr_json):
                    rc_json = run(args_json, REPO_ROOT)
            self.assertEqual(rc_json, 0)
            combined = json.loads(stdout_json.getvalue())
            self.assertEqual(combined["record"]["status"], "succeeded")
            self.assertEqual(combined["billing_tokens"], 300)
            self.assertEqual(combined["deployment_info"]["base_url"], "http://127.0.0.1:19499/")
            self.assertNotIn(DEFAULT_ADMIN_PASSWORD, Path(combined["record_file"]).read_text(encoding="utf-8"))

            # Test --show (text and --json)
            args_show = parser.parse_args(
                [
                    "--show",
                    "supermarket_default",
                    "--workdir",
                    str(tmp_path),
                    "--record-dir",
                    str(record_dir),
                ]
            )
            stdout_show = io.StringIO()
            with contextlib.redirect_stdout(stdout_show):
                rc_show = run(args_show, REPO_ROOT)
            self.assertEqual(rc_show, 0)
            self.assertIn("http://127.0.0.1:19499/login", stdout_show.getvalue())
            self.assertIn("billing=300 | total=1,100", stdout_show.getvalue())

            args_show_json = parser.parse_args(
                [
                    "--show",
                    str(tmp_path / "supermarket_default" / "deployment_info.json"),
                    "--record-dir",
                    str(record_dir),
                    "--json",
                ]
            )
            stdout_show_json = io.StringIO()
            with contextlib.redirect_stdout(stdout_show_json):
                rc_show_json = run(args_show_json, REPO_ROOT)
            self.assertEqual(rc_show_json, 0)
            shown_payload = json.loads(stdout_show_json.getvalue())
            self.assertEqual(shown_payload["deployment_info"]["application"], "SuperMarket")
            self.assertEqual(shown_payload["billing_tokens"], 300)

    def test_launcher_validate_only_from_outside_repo(self):
        launcher = REPO_ROOT / "webcrafter-lite"
        self.assertTrue(launcher.is_file())
        self.assertTrue(os.access(launcher, os.X_OK))
        proc = subprocess.run(
            [str(launcher), "https://github.com/ZongXR/SuperMarket", "--validate-only", "--json"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["validated"])
        self.assertTrue(data["port_auto_selected"])
        self.assertEqual(data["parameters"]["application"], "SuperMarket")
        self.assertEqual(data["parameters"]["mode"], "pragmatic")
        self.assertEqual(data["parameters"]["sandbox"], "danger-full-access")
        self.assertEqual(data["parameters"]["approval"], "never")
        self.assertEqual(Path(data["parameters"]["workdir"]).resolve(), REPO_ROOT.resolve())


if __name__ == "__main__":
    unittest.main()
