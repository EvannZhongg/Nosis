import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runtime.settings import (
    EnvironmentReloader,
    SettingsStore,
    configuration_fingerprint,
)


PROVIDERS = {
    "main_agent": {"model": "first/default", "vision_model": ""},
    "fast_model": {"model": ""},
    "subagent": {"model": "", "vision_model": ""},
    "subagent_roles": {},
    "providers": {"first": {"models": {"default": {"model": "openai/first"}}, "key": "${FIRST_KEY}"}},
}

AGENT = {
    "default_permission_preset": "ask_for_approval",
    "max_same_tool_calls": 5,
    "output_reserve_tokens": 100,
    "generate_session_title": False,
    "max_generation_tokens": None,
    "provider": {"request_timeout_seconds": 300, "max_retries": 2},
    "scratch_workspace_root": "~/.nosis/workspaces/scratch",
    "workspace_instruction_files": ["AGENTS.md"],
    "skills": {"global_paths": ["skills"], "workspace_paths": []},
    "context": {"compression": {"enabled": True, "trigger_ratio": None, "keep_recent_units": 4, "user_anchor_token_budget": 2000}},
    "main_agent": {"tools": {"read_file": True}},
    "subagent_roles": {},
    "mcp": {"enabled": False, "servers": {}},
}


class SettingsStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "provider_config.json").write_text(json.dumps(PROVIDERS), encoding="utf-8")
        (self.root / "agent_config.json").write_text(json.dumps(AGENT), encoding="utf-8")
        (self.root / "skills").mkdir()
        (self.root / "plugins").mkdir()
        self.store = SettingsStore(self.root)

    def test_snapshot_redacts_provider_secret(self) -> None:
        (self.root / ".env").write_text("FIRST_KEY=secret\n", encoding="utf-8")
        snapshot = self.store.snapshot()
        self.assertNotIn("secret", json.dumps(snapshot))
        self.assertEqual(snapshot["providers"][0]["credential"], {
            "source": "env", "env_name": "FIRST_KEY", "configured": True,
        })
        self.assertEqual(snapshot["agent"]["memory"], {
            "enabled": True,
            "global_max_tokens": 2000,
            "workspace_max_tokens": 3000,
        })

    def test_snapshot_decodes_each_configuration_once(self) -> None:
        with patch("json.load", wraps=json.load) as decode:
            self.store.snapshot()
        for path in (self.store.agent_path, self.store.provider_path):
            with self.subTest(path=path):
                reads = [
                    call.args[0].name for call in decode.call_args_list
                    if Path(call.args[0].name) == path
                ]
                self.assertEqual(len(reads), 1)

    def test_snapshot_and_model_loading_agree_on_literal_credentials(self) -> None:
        from agent_runtime.config import load_config

        for key in ("${}", "${bad name}", "${1SECRET}", "${A-B}", "${A}${B}", "prefix${A}"):
            with self.subTest(key=key):
                document = {**PROVIDERS, "providers": {"first": {
                    "models": {"default": {"model": "openai/first"}},
                    "key": key,
                }}}
                self.store.provider_path.write_text(json.dumps(document), encoding="utf-8")
                self.assertEqual(self.store.snapshot()["providers"][0]["credential"], {
                    "source": "inline", "env_name": None, "configured": True,
                })
                self.assertEqual(load_config(self.store.provider_path).key, key)

    def test_snapshot_loads_configured_global_skill_paths(self) -> None:
        external = self.root / "shared-skills" / "demo"
        external.mkdir(parents=True)
        (external / "SKILL.md").write_text(
            "---\nname: shared\ndescription: Shared skill.\n---\n",
            encoding="utf-8",
        )
        document = json.loads(self.store.agent_path.read_text(encoding="utf-8"))
        document["skills"]["global_paths"] = ["shared-skills"]
        self.store.agent_path.write_text(json.dumps(document), encoding="utf-8")

        snapshot = self.store.snapshot()

        self.assertEqual([skill["name"] for skill in snapshot["skills"]], ["shared"])

    def test_provider_save_is_validated_and_writes_secret_to_dotenv(self) -> None:
        snapshot = self.store.save_provider("second", {
            "models": {"default": {"model": "openai/second", "max_context_tokens": 1000}},
            "url": "https://example.test/v1",
            "api_key": {"action": "set", "value": "new-secret"},
            "default_model": "default",
        })
        document = json.loads((self.root / "provider_config.json").read_text())
        self.assertEqual(document["main_agent"]["model"], "second/default")
        self.assertEqual(document["providers"]["second"]["key"], "${NOSIS_SECOND_API_KEY}")
        self.assertIn("NOSIS_SECOND_API_KEY=new-secret", (self.root / ".env").read_text())
        self.assertEqual(snapshot["default_model"], "second/default")

    def test_invalid_agent_update_does_not_replace_file(self) -> None:
        before = (self.root / "agent_config.json").read_text()
        with self.assertRaises(ValueError):
            self.store.save_agent({"max_same_tool_calls": 0})
        self.assertEqual((self.root / "agent_config.json").read_text(), before)

    def test_search_history_is_exposed_as_a_main_agent_tool_setting(self) -> None:
        tools = self.store.snapshot()["agent"]["tools"]
        self.assertFalse(tools["search_history"])
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                tools["search_history"] = enabled
                snapshot = self.store.save_agent({"tools": tools})
                self.assertEqual(snapshot["agent"]["tools"]["search_history"], enabled)
                self.assertEqual(self.store.snapshot()["agent"]["tools"]["search_history"], enabled)

    def test_saves_and_reads_default_permissions(self) -> None:
        for preset in ("workspace_access", "full_access", "ask_for_approval"):
            with self.subTest(preset=preset):
                snapshot = self.store.save_agent({"default_permission_preset": preset})
                self.assertEqual(snapshot["agent"]["default_permission_preset"], preset)
                self.assertEqual(self.store.snapshot()["agent"]["default_permission_preset"], preset)
                self.assertEqual(json.loads(self.store.agent_path.read_text())["default_permission_preset"], preset)

    def test_rejects_invalid_default_permissions_without_writing(self) -> None:
        before = self.store.agent_path.read_bytes()
        for preset in (None, "invalid", True, [], {}):
            with self.subTest(preset=preset):
                with self.assertRaisesRegex(ValueError, "default_permission_preset"):
                    self.store.save_agent({"default_permission_preset": preset})
                self.assertEqual(self.store.agent_path.read_bytes(), before)

    def test_clearing_provider_secret_removes_its_dotenv_reference(self) -> None:
        (self.root / ".env").write_text("FIRST_KEY=secret\nOTHER=kept\n", encoding="utf-8")
        snapshot = self.store.save_provider("first", {
            "models": {"default": {"model": "openai/first"}},
            "api_key": {"action": "clear"},
        })
        self.assertEqual((self.root / ".env").read_text(), "OTHER=kept\n")
        self.assertEqual(snapshot["providers"][0]["credential"]["source"], "none")

    def test_agent_update_preserves_scratch_workspace_root(self) -> None:
        self.store.save_agent({"max_same_tool_calls": 6})

        document = json.loads((self.root / "agent_config.json").read_text())
        self.assertEqual(
            document["scratch_workspace_root"],
            "~/.nosis/workspaces/scratch",
        )
        self.assertEqual(
            document["provider"],
            {"request_timeout_seconds": 300, "max_retries": 2},
        )

    def test_agent_save_preserves_unknown_config_fields(self) -> None:
        document = json.loads(self.store.agent_path.read_text(encoding="utf-8"))
        document["extra"] = {"enabled": False}
        document["memory"] = {"enabled": False, "extra": "metadata"}
        document["subagent_roles"] = {
            "researcher": {"description": "Reads.", "tools": {}, "extra": []},
        }
        for field in ("provider", "skills", "context", "main_agent"):
            document[field]["extra"] = "metadata"
        document["context"]["compression"]["extra"] = True
        self.store.agent_path.write_text(json.dumps(document), encoding="utf-8")

        snapshot = self.store.save_agent({"max_same_tool_calls": 6})

        self.assertEqual(snapshot["agent"]["max_same_tool_calls"], 6)
        self.assertFalse(snapshot["agent"]["memory"]["enabled"])
        document["max_same_tool_calls"] = 6
        self.assertEqual(
            json.loads(self.store.agent_path.read_text(encoding="utf-8")), document,
        )
        self.store.save_agent(self.store.snapshot()["agent"])
        updated = json.loads(self.store.agent_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["extra"], {"enabled": False})
        self.assertEqual(updated["context"]["extra"], "metadata")
        self.assertEqual(updated["context"]["compression"]["extra"], True)
        self.assertEqual(updated["memory"]["extra"], "metadata")
        self.assertEqual(updated["main_agent"]["extra"], "metadata")
        self.assertEqual(updated["subagent_roles"]["researcher"]["extra"], [])

    def test_provider_save_preserves_unknown_config_fields(self) -> None:
        document = json.loads(self.store.provider_path.read_text(encoding="utf-8"))
        document["extra"] = {"enabled": False}
        document["providers"]["first"]["extra"] = "metadata"
        for field in ("main_agent", "subagent", "fast_model"):
            document[field]["extra"] = []
        document["subagent_roles"] = {
            "researcher": {"model": "first/default", "extra": True},
        }
        document["image_generation"] = {
            "provider": "first", "model": "image-model", "extra": {},
        }
        self.store.provider_path.write_text(json.dumps(document), encoding="utf-8")

        snapshot = self.store.save_provider("first", {"models": {"default": {"model": "openai/updated"}}})

        self.assertEqual(snapshot["providers"][0]["models"]["default"]["model"], "openai/updated")
        document["providers"]["first"]["models"]["default"]["model"] = "openai/updated"
        self.assertEqual(
            json.loads(self.store.provider_path.read_text(encoding="utf-8")), document,
        )
        routing = self.store.snapshot()["routing"]
        routing["roles"] = {"researcher": {"model": "first/default"}}
        self.store.save_routing(routing)
        self.assertEqual(
            json.loads(self.store.provider_path.read_text(encoding="utf-8")), document,
        )

    def test_user_anchor_budget_survives_settings_round_trip(self) -> None:
        agent = self.store.snapshot()["agent"]
        self.assertEqual(agent["context"]["compression"]["user_anchor_token_budget"], 2000)
        agent["context"]["compression"]["user_anchor_token_budget"] = 3500

        snapshot = self.store.save_agent(agent)

        self.assertEqual(
            snapshot["agent"]["context"]["compression"]["user_anchor_token_budget"],
            3500,
        )
        document = json.loads(self.store.agent_path.read_text(encoding="utf-8"))
        self.assertEqual(document["context"]["compression"]["user_anchor_token_budget"], 3500)

    def test_mcp_toggle_preserves_server_configuration(self) -> None:
        document = json.loads(
            (self.root / "agent_config.json").read_text(encoding="utf-8")
        )
        server = {
            "enabled": True,
            "transport": "streamable_http",
            "url": "https://example.test/mcp",
        }
        document["mcp"]["servers"]["demo"] = server
        (self.root / "agent_config.json").write_text(
            json.dumps(document),
            encoding="utf-8",
        )

        self.store.save_agent({"mcp_enabled": True})

        updated = json.loads(
            (self.root / "agent_config.json").read_text(encoding="utf-8")
        )
        self.assertTrue(updated["mcp"]["enabled"])
        self.assertEqual(updated["mcp"]["servers"]["demo"], server)

    def test_subagent_mcp_selection_survives_settings_round_trip(self) -> None:
        selection = {"analyzer": True, "docs": {"search": True}, "writer": {"write": False}}
        self.store.save_agent({"subagent_roles": {
            "researcher": {"description": "Reads.", "tools": {}, "mcp": selection},
        }})
        agent = self.store.snapshot()["agent"]
        self.assertEqual(agent["subagent_roles"]["researcher"]["mcp"], selection)
        agent["max_same_tool_calls"] = 6
        self.store.save_agent(agent)
        document = json.loads(self.store.agent_path.read_text(encoding="utf-8"))
        self.assertEqual(document["subagent_roles"]["researcher"]["mcp"], selection)

    def test_agent_update_reports_missing_scratch_workspace_root(self) -> None:
        document = json.loads(
            (self.root / "agent_config.json").read_text(encoding="utf-8")
        )
        document.pop("scratch_workspace_root")
        (self.root / "agent_config.json").write_text(
            json.dumps(document),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(
            ValueError,
            "missing required config field 'scratch_workspace_root'.*add an absolute path",
        ):
            self.store.save_agent({"max_same_tool_calls": 6})

    def test_rejects_a_stale_revision(self) -> None:
        revision = configuration_fingerprint(self.root)
        (self.root / ".env").write_text("FIRST_KEY=changed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "configuration changed"):
            self.store.save_agent({"max_same_tool_calls": 6}, revision)

    def test_im_configuration_does_not_invalidate_execution_configuration(self) -> None:
        revision = configuration_fingerprint(self.root)
        (self.root / "im_channels.json").write_text('{"channels": []}', encoding="utf-8")
        self.assertEqual(configuration_fingerprint(self.root), revision)

    def test_rejects_secret_line_breaks(self) -> None:
        with self.assertRaisesRegex(ValueError, "line breaks"):
            self.store.save_provider("first", {
                "models": {"default": {"model": "openai/first", "max_context_tokens": None}},
                "url": None,
                "api_key": {"action": "set", "value": "first\nSECOND=leak"},
            })

    def test_rejects_unknown_reasoning_parameter_before_saving(self) -> None:
        before = self.store.provider_path.read_text(encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "unsupported field.*typo"):
            self.store.save_provider("first", {
                "models": {"default": {"model": "openai/first", "reasoning_parameters": {"typo": True}}},
            })

        self.assertEqual(
            self.store.provider_path.read_text(encoding="utf-8"),
            before,
        )

    def test_shared_connection_and_independent_profiles(self) -> None:
        from agent_runtime.config import load_config, load_fast_config
        models = {
            "main": {"model": "vendor/large", "api": "responses", "reasoning_effort": "high"},
            "fast": {"model": "vendor/small", "api": "chat_completions", "max_context_tokens": 4000},
        }
        snapshot = self.store.save_provider("relay", {
            "url": "https://example.test", "api_key": {"action": "set", "value": "shared-secret"},
            "models": models, "default_model": "main",
        })
        self.assertNotIn("shared-secret", json.dumps(snapshot))
        self.store.save_routing({**snapshot["routing"], "fast_model": "relay/fast"})
        main = load_config(self.store.provider_path)
        fast = load_fast_config(self.store.provider_path)
        self.assertEqual((main.key, fast.key), ("shared-secret", "shared-secret"))
        self.assertEqual(main.url, fast.url)
        self.assertEqual((main.model, main.api, main.reasoning_effort), ("vendor/large", "responses", "high"))
        self.assertEqual((fast.model, fast.api, fast.max_context_tokens), ("vendor/small", "chat_completions", 4000))
        before = self.store.provider_path.read_bytes()
        for invalid in ({}, {"main": models["main"]}, {**models, "a/b": models["fast"]},
                        {**models, "bad": {"model": "bad", "key": "secret"}}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.save_provider("relay", {"models": invalid})
            self.assertEqual(before, self.store.provider_path.read_bytes())

    def test_provider_protocol_round_trip(self) -> None:
        from agent_runtime.config import load_config
        for api in ("responses", "chat_completions", None):
            snapshot = self.store.save_provider("relay", {
                "models": {"default": {"model": "custom-model", "api": api}},
            })
            provider = next(p for p in snapshot["providers"] if p["id"] == "relay")
            self.assertEqual(provider["models"]["default"].get("api"), api)
            self.assertEqual(load_config(self.store.provider_path, "relay/default").api, api)

    def test_invalid_protocol_and_nested_reasoning_do_not_replace_config(self) -> None:
        before = self.store.provider_path.read_text(encoding="utf-8")
        for settings in ({"api": "automatic"}, {"api": []},
                         {"reasoning_parameters": {"thinking": True}},
                         {"reasoning_parameters": {"extra_body": {"reasoning": "high"}}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.store.save_provider("first", {"models": {"default": {"model": "gpt-6-astra", **settings}}})
            self.assertEqual(self.store.provider_path.read_text(encoding="utf-8"), before)

    def test_invalid_provider_fields_do_not_write_config_or_credentials(self) -> None:
        self.store.env_path.write_text("FIRST_KEY=original\n", encoding="utf-8")
        before_config = self.store.provider_path.read_bytes()
        before_env = self.store.env_path.read_bytes()
        invalid_settings = (
            {"model": None}, {"model": 123}, {"model": " "},
            {"url": []}, {"url": " "},
            {"max_context_tokens": True}, {"max_context_tokens": 0},
            {"max_context_tokens": "1000"},
            {"reasoning_effort": []}, {"reasoning_effort": "balanced"},
            {"reasoning_parameters": []}, {"reasoning_parameters": "invalid"},
            {"reasoning_parameters": {"typo": True}},
            {"api": []}, {"api": "automatic"},
        )
        for settings in invalid_settings:
            with self.subTest(settings=settings):
                profile = {"model": "openai/first", **settings}
                url = profile.pop("url", None)
                with self.assertRaises(ValueError):
                    self.store.save_provider("first", {
                        "models": {"default": profile}, "url": url,
                        "api_key": {"action": "set", "value": "replacement"},
                    })
                self.assertEqual(self.store.provider_path.read_bytes(), before_config)
                self.assertEqual(self.store.env_path.read_bytes(), before_env)

    def test_provider_normalization_and_optional_field_update_semantics(self) -> None:
        payload = {
            "model": " openai/first ",
            "max_context_tokens": 1000, "reasoning_effort": " HIGH ",
            "reasoning_parameters": {"thinking": {"budget_tokens": 1024}},
            "api": "responses",
        }
        self.store.save_provider("first", {"models": {"default": payload}, "url": " https://example.test/v1 "})
        saved = json.loads(self.store.provider_path.read_text(encoding="utf-8"))["providers"]["first"]
        self.assertEqual(saved, {
            "models": {"default": {**payload, "model": "openai/first", "reasoning_effort": "high"}},
            "url": "https://example.test/v1", "key": "${FIRST_KEY}",
        })
        self.assertEqual(payload["reasoning_effort"], " HIGH ")

        self.store.save_provider("first", {"models": {"default": {
            "model": "openai/updated", "reasoning_effort": None,
            "reasoning_parameters": None, "api": None,
        }}})
        cleared = json.loads(self.store.provider_path.read_text(encoding="utf-8"))["providers"]["first"]
        self.assertEqual(cleared, {"models": {"default": {"model": "openai/updated"}}, "key": "${FIRST_KEY}"})

    def test_provider_save_still_validates_other_entries_and_routes(self) -> None:
        for settings in ({"providers": {"second": {"models": {"default": {"model": "openai/second"}}, "url": []}}},
                         {"fast_model": {"model": "missing/default"}}):
            with self.subTest(settings=settings):
                document = {**PROVIDERS, **settings}
                document["providers"] = {**PROVIDERS["providers"], **settings.get("providers", {})}
                self.store.provider_path.write_text(json.dumps(document), encoding="utf-8")
                before = self.store.provider_path.read_bytes()
                with self.assertRaises(ValueError):
                    self.store.save_provider("first", {"models": {"default": {"model": "openai/updated"}}})
                self.assertEqual(self.store.provider_path.read_bytes(), before)

    def test_preserves_dotenv_comments_and_unrelated_values(self) -> None:
        (self.root / ".env").write_text("# local values\nOTHER=value\nFIRST_KEY=old\n", encoding="utf-8")
        self.store.save_provider("first", {
            "models": {"default": {"model": "openai/first", "max_context_tokens": None}},
            "url": None,
            "api_key": {"action": "set", "value": "new"},
        })
        content = (self.root / ".env").read_text()
        self.assertIn("# local values", content)
        self.assertIn("OTHER=value", content)
        self.assertIn("FIRST_KEY=new", content)

    def test_dotenv_updates_preserve_unicode_separators_in_unrelated_values(self) -> None:
        path = self.root / ".env"
        for separator in ("\u2028", "\u2029", "\x85"):
            for newline in ("\n", "\r\n", "\r"):
                for action in ("set", "clear"):
                    with self.subTest(separator=repr(separator), newline=repr(newline), action=action), patch.dict(os.environ, {}, clear=True):
                        value = f"first{separator}second"
                        prefix = f"# local{separator}values\nOTHER='{value}'\n"
                        path.write_bytes((prefix + "FIRST_KEY=old\n").replace("\n", newline).encode("utf-8"))
                        self.store.provider_path.write_text(json.dumps(PROVIDERS), encoding="utf-8")
                        store = SettingsStore(self.root)
                        api_key = {"action": action}
                        if action == "set":
                            api_key["value"] = "new"
                        store.save_provider("first", {
                            "models": {"default": {"model": "openai/first"}},
                            "api_key": api_key,
                        })
                        expected = prefix + ("FIRST_KEY=new\n" if action == "set" else "")
                        self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
                        self.assertEqual(os.environ["OTHER"], value)

    def test_updates_provider_routing(self) -> None:
        snapshot = self.store.snapshot()
        updated = self.store.save_routing({
            "main_agent": "first/default",
            "vision_model": None,
            "subagent": "first/default",
            "subagent_vision_model": None,
            "roles": {},
        }, snapshot["revision"])
        self.assertEqual(updated["routing"]["subagent"], "first/default")

    def test_updates_fast_model_routing(self) -> None:
        document = json.loads(self.store.provider_path.read_text(encoding="utf-8"))
        document["providers"]["second"] = {"models": {"default": {"model": "openai/second"}}}
        self.store.provider_path.write_text(json.dumps(document), encoding="utf-8")
        routing = self.store.snapshot()["routing"]
        self.assertIsNone(routing["fast_model"])
        routing["fast_model"] = "second/default"
        snapshot = self.store.save_routing(routing)
        self.assertEqual(snapshot["routing"]["fast_model"], "second/default")
        self.assertEqual(json.loads(self.store.provider_path.read_text())["fast_model"], {"model": "second/default"})
        routing["fast_model"] = "missing"
        with self.assertRaisesRegex(ValueError, "fast_model.model"):
            self.store.save_routing(routing)

    def test_provider_save_preserves_image_generation_config(self) -> None:
        document = json.loads(
            (self.root / "provider_config.json").read_text(encoding="utf-8")
        )
        document["image_generation"] = {
            "provider": "first",
            "model": "openai/image-model",
        }
        (self.root / "provider_config.json").write_text(
            json.dumps(document), encoding="utf-8"
        )

        self.store.save_provider(
            "first",
            {
                "models": {"default": {"model": "openai/first", "max_context_tokens": None}},
                "url": None,
                "api_key": {"action": "keep"},
            },
        )

        saved = json.loads(
            (self.root / "provider_config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            saved["image_generation"],
            {"provider": "first", "model": "openai/image-model"},
        )


class EnvironmentReloaderTest(unittest.TestCase):
    def test_reloads_changes_and_removes_deleted_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / ".env"
            path.write_text("TOKEN=first\n", encoding="utf-8")
            reloader = EnvironmentReloader(path)
            reloader.reload()
            self.assertEqual(os.environ["TOKEN"], "first")
            self.assertEqual(reloader.loaded_names, frozenset({"TOKEN"}))
            path.write_text("TOKEN=second\n", encoding="utf-8")
            reloader.reload()
            self.assertEqual(os.environ["TOKEN"], "second")
            path.write_text("", encoding="utf-8")
            reloader.reload()
            self.assertNotIn("TOKEN", os.environ)
            self.assertEqual(reloader.loaded_names, frozenset())


if __name__ == "__main__":
    unittest.main()
