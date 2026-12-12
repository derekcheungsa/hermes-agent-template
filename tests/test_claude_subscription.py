"""Claude Code (subscription) setup: status, plugin install and provider switch.

No test here starts the real Claude Code CLI or contacts Anthropic: the CLI is
replaced by a recorded `claude auth status` answer.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_v2026_9_24_config_safety import ConfigSafetyFixture

PROVIDER = "claude-subscription-directsdk-experimental"
SIGNED_IN = json.dumps({
    "loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max",
    "email": "owner@example.com", "orgName": "Example Org", "orgId": "org-synthetic",
})
SIGNED_OUT = json.dumps({"loggedIn": False, "authMethod": "none"})


def request(body=None):
    return SimpleNamespace(json=AsyncMock(return_value=body or {}))


def payload(response):
    return json.loads(response.body)


class ClaudeSubscriptionTests(ConfigSafetyFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server.guard = lambda _: None
        self.server.preparation["state"] = "ready"
        self.server.gw.restart = AsyncMock(return_value=True)
        self.server.dash.restart = AsyncMock(return_value=True)
        self.config = self.home / "config.yaml"
        self.env = self.home / ".env"
        self.calls = []

    def install_plugin(self, name=PROVIDER):
        plugin = self.home / "plugins" / "claude-subscription-directsdk"
        plugin.mkdir(parents=True)
        (plugin / "plugin.yaml").write_text(f"name: {name}\nkind: model-provider\nversion: 0.5.2\n")
        (plugin / "__init__.py").write_text("")

    def fake_cli(self, auth_stdout=SIGNED_IN, returncode=0):
        """Answer `claude --version` and `claude auth status` without a CLI."""
        self.server._claude_cli = lambda: "/usr/local/bin/claude"

        def run(argv, **kwargs):
            self.calls.append((argv, kwargs))
            if argv[1:] == ["--version"]:
                return SimpleNamespace(stdout="2.1.332 (Claude Code)\n", returncode=0)
            return SimpleNamespace(stdout=auth_stdout, returncode=returncode)

        patcher = patch("subprocess.run", side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def seed_custom_endpoint(self):
        self.config.write_text(
            "# preserve me\nmodel:\n  provider: custom\n  default: other-model\n"
            "  base_url: https://llm.example.com/v1\n  api_key: synthetic-key\n"
            "mcp_servers:\n  keep:\n    command: preserved\n")
        self.env.write_text("CUSTOM_PROVIDER_API_KEY=synthetic-key\nLLM_MODEL=other-model\n")

    def model_block(self):
        return self.server._read_config_for_write(self.config)["model"]

    def test_plugin_is_found_by_its_manifest_name_only(self):
        self.assertFalse(self.server._claude_plugin_present())
        self.install_plugin(name="some-other-provider")
        self.assertFalse(self.server._claude_plugin_present())
        (self.home / "plugins" / "claude-subscription-directsdk" / "plugin.yaml").write_text(
            f"name: {PROVIDER}\nkind: model-provider\n")
        self.assertTrue(self.server._claude_plugin_present())

    def test_status_without_cli_starts_nothing(self):
        self.server._claude_cli = lambda: ""
        with patch("subprocess.run", side_effect=AssertionError("no CLI to start")):
            status = self.server._claude_status()
        self.assertEqual((status["cli"], status["plugin"], status["logged_in"]), (False, False, False))

    def test_status_reports_plan_but_never_the_account_identity(self):
        self.fake_cli()
        self.install_plugin()
        status = self.server._claude_status()
        self.assertTrue(status["cli"] and status["plugin"] and status["logged_in"])
        self.assertEqual((status["cli_version"], status["plan"]), ("2.1.332", "max"))
        text = json.dumps(status)
        for private in ("owner@example.com", "Example Org", "org-synthetic"):
            self.assertNotIn(private, text)

    def test_status_never_hands_provider_keys_to_the_cli(self):
        self.fake_cli(SIGNED_OUT, returncode=1)
        self.env.write_text("ANTHROPIC_API_KEY=synthetic-anthropic\nOPENROUTER_API_KEY=synthetic-openrouter\n")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-process-key", "PATH": "/usr/bin"}):
            status = self.server._claude_status()
        self.assertFalse(status["logged_in"])
        self.assertEqual(status["plan"], "")
        self.assertTrue(self.calls)
        for _, kwargs in self.calls:
            self.assertFalse([k for k in kwargs["env"] if k.endswith("_API_KEY")])
            self.assertEqual(kwargs["env"]["DISABLE_AUTOUPDATER"], "1")

    def test_unreadable_status_output_falls_back_to_the_exit_code(self):
        self.fake_cli("not json", returncode=1)
        self.assertFalse(self.server._claude_status()["logged_in"])

    def test_config_is_complete_only_with_cli_plugin_and_model(self):
        self.config.write_text(f"model:\n  provider: {PROVIDER}\n  default: sonnet\n")
        self.server._claude_cli = lambda: "/usr/local/bin/claude"
        self.assertFalse(self.server.is_config_complete({}))
        self.install_plugin()
        self.assertTrue(self.server.is_config_complete({}))
        self.server._claude_cli = lambda: ""
        self.assertFalse(self.server.is_config_complete({}))

    async def test_select_switches_provider_and_drops_old_endpoint_routing(self):
        self.fake_cli()
        self.install_plugin()
        self.seed_custom_endpoint()
        response = await self.server.api_claude_subscription_select(request({"model": "opus"}))
        self.assertEqual(response.status_code, 200, payload(response))
        model = self.model_block()
        self.assertEqual((model["provider"], model["default"]), (PROVIDER, "opus"))
        for stale in ("base_url", "api_key"):
            self.assertNotIn(stale, model)
        config = self.server._read_config_for_write(self.config)
        self.assertEqual(config["mcp_servers"]["keep"]["command"], "preserved")
        env = self.server.read_env(self.env)
        self.assertEqual((env["LLM_MODEL"], env["_MODEL_CLAUDE_SUBSCRIPTION"]), ("opus", "opus"))
        self.assertEqual(env["CUSTOM_PROVIDER_API_KEY"], "synthetic-key")
        self.server.gw.restart.assert_awaited_once()
        self.server.dash.restart.assert_awaited_once()
        self.assertTrue(payload(response)["config_complete"])

    async def test_select_is_refused_until_every_step_is_done(self):
        self.seed_custom_endpoint()
        before = (self.config.read_bytes(), self.env.read_bytes())

        async def attempt(model="sonnet"):
            response = await self.server.api_claude_subscription_select(request({"model": model}))
            self.assertEqual((self.config.read_bytes(), self.env.read_bytes()), before)
            return response

        self.server._claude_cli = lambda: ""
        self.assertEqual((await attempt()).status_code, 409)             # no CLI
        self.fake_cli(SIGNED_OUT, returncode=1)
        self.assertIn("plugin", payload(await attempt())["error"])      # no plugin
        self.install_plugin()
        self.assertIn("claude auth login", payload(await attempt())["error"])  # not signed in
        self.assertEqual((await attempt("bad model; rm")).status_code, 400)
        self.assertEqual((await attempt("")).status_code, 400)
        self.server.gw.restart.assert_not_awaited()

    async def test_failed_save_restores_both_files(self):
        self.fake_cli()
        self.install_plugin()
        self.seed_custom_endpoint()
        before = (self.config.read_bytes(), self.env.read_bytes())
        self.server.write_env = Mock(side_effect=OSError("disk full"))
        response = await self.server.api_claude_subscription_select(request({"model": "sonnet"}))
        self.assertEqual(response.status_code, 500)
        self.assertEqual((self.config.read_bytes(), self.env.read_bytes()), before)
        self.server.gw.restart.assert_not_awaited()

    async def test_install_uses_the_reviewed_catalog_entry_without_prompts(self):
        self.fake_cli(SIGNED_OUT, returncode=1)

        async def run_cli(*args, timeout):
            self.assertEqual(args, ("plugins", "install", "claude-subscription-directsdk", "--no-enable"))
            self.install_plugin()
            return 0, "Installed"

        self.server._run_hermes_cli = run_cli
        response = await self.server.api_claude_subscription_install(request())
        self.assertEqual(response.status_code, 200, payload(response))
        self.assertTrue(payload(response)["plugin"])

    async def test_install_failure_reports_the_last_line_and_changes_nothing(self):
        self.fake_cli(SIGNED_OUT, returncode=1)
        self.server._run_hermes_cli = AsyncMock(return_value=(1, "Cloning...\nError: catalog is unreachable\n"))
        response = await self.server.api_claude_subscription_install(request())
        self.assertEqual(response.status_code, 502)
        self.assertIn("catalog is unreachable", payload(response)["error"])
        self.assertFalse((self.home / "plugins").exists())

    async def test_install_waits_for_preparation(self):
        self.fake_cli()
        self.server.preparation["state"] = "running"
        self.server._run_hermes_cli = AsyncMock(side_effect=AssertionError("must not run"))
        response = await self.server.api_claude_subscription_install(request())
        self.assertEqual(response.status_code, 409)

    async def test_status_endpoint_marks_the_active_provider(self):
        self.fake_cli()
        self.install_plugin()
        self.config.write_text(f"model:\n  provider: {PROVIDER}\n  default: haiku\n")
        data = payload(await self.server.api_claude_subscription_status(request()))
        self.assertEqual((data["selected"], data["model"]), (True, "haiku"))


if __name__ == "__main__":
    unittest.main()
