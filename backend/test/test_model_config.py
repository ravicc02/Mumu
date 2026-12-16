from __future__ import annotations

import os
import tempfile
import unittest
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main
from app.config import Settings
from app.db import Database


class ModelConfigTests(unittest.TestCase):
    def test_reasoning_and_secondary_model_are_effective(self) -> None:
        original_database = main.database
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = Settings(data_root=Path(temp_dir))
            settings.ensure_directories()
            database = Database(settings)
            database.initialize()
            database.set_setting(
                "model_config",
                {
                    "provider_name": "test",
                    "base_url": "https://example.test/v1",
                    "api_key": "secret",
                    "models": ["primary-model", "fallback-model"],
                    "reasoning_effort": "high",
                },
            )
            main.database = database
            class MemorySecretStore:
                def __init__(self):
                    self.values = {}

                def put(self, reference, value):
                    self.values[reference] = value

                def get(self, reference):
                    return self.values[reference]

            memory_store = MemorySecretStore()
            secret_store_patch = patch("app.services.agents.config.secret_store_for", return_value=memory_store) if sys.platform == "linux" else nullcontext()
            try:
                with secret_store_patch:
                    effective = main.effective_settings()
                self.assertEqual(effective.openai_model, "primary-model")
                self.assertEqual(
                    effective.openai_fallback_model,
                    "fallback-model",
                )
                self.assertEqual(effective.reasoning_effort, "high")
                self.assertEqual(
                    len(list(settings.secrets_root.glob("*.bin"))),
                    0 if sys.platform == "linux" else 1,
                )
                self.assertNotIn(
                    "api_key",
                    database.get_setting("model_config"),
                )
            finally:
                main.database = original_database


class ModelConfigApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        temp_dir = Path(self._temp.name)
        self.settings = Settings(data_root=temp_dir, openai_api_key="")
        self.settings.ensure_directories()
        self.database = Database(self.settings)
        self.database.initialize()
        self._database_patch = patch.object(main, "database", self.database)
        self._settings_patch = patch.object(main, "settings", self.settings)
        self._database_patch.start()
        self._settings_patch.start()
        self.addCleanup(self._settings_patch.stop)
        self.addCleanup(self._database_patch.stop)
        self.addCleanup(self._temp.cleanup)
        if sys.platform == "linux":
            class MemorySecretStore:
                def __init__(self): self.values = {}
                def put(self, reference, value): self.values[reference] = value
                def get(self, reference): return self.values[reference]
            secrets = patch("app.services.agents.config.secret_store_for", return_value=MemorySecretStore())
            secrets.start()
            self.addCleanup(secrets.stop)
        self.client = TestClient(main.app)

    def test_multi_provider_round_trip(self) -> None:
        response = self.client.put(
            "/api/model-config",
            json={
                "reasoning_effort": "medium",
                "providers": [
                    {
                        "name": "primary",
                        "base_url": "https://a.test/v1",
                        "api_key": "k1",
                        "models": ["m-a"],
                        "use_responses_api": True,
                    },
                    {
                        "name": "backup",
                        "base_url": "https://b.test/v1",
                        "api_key": "k2",
                        "models": ["m-b"],
                        "api_format": "anthropic",
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        providers = response.json()["providers"]
        self.assertEqual([item["id"] for item in providers], ["primary", "backup"])
        self.assertTrue(providers[0]["use_responses_api"])
        self.assertEqual(providers[1]["api_format"], "anthropic")

        fetched = self.client.get("/api/model-config")
        self.assertEqual(fetched.status_code, 200)
        body = fetched.json()
        self.assertEqual([item["name"] for item in body["providers"]], ["primary", "backup"])
        self.assertTrue(body["providers"][0]["default"])
        self.assertFalse(body["providers"][1]["default"])
        self.assertTrue(body["providers"][0]["api_key_configured"])

    def test_single_provider_payload_still_supported(self) -> None:
        response = self.client.put(
            "/api/model-config",
            json={
                "provider_name": "legacy",
                "base_url": "https://legacy.test/v1",
                "api_key": "k",
                "models": ["m-1", "m-2"],
                "reasoning_effort": "high",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["models"], ["m-1", "m-2"])

    def test_missing_address_is_rejected_with_actionable_error(self) -> None:
        response = self.client.put(
            "/api/model-config",
            json={
                "provider_name": "broken",
                "api_key": "k",
                "models": ["m-1"],
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_anthropic_with_responses_api_is_rejected(self) -> None:
        response = self.client.put(
            "/api/model-config",
            json={
                "reasoning_effort": "high",
                "providers": [
                    {
                        "name": "mixed",
                        "base_url": "https://a.test/v1",
                        "api_key": "k",
                        "models": ["m"],
                        "api_format": "anthropic",
                        "use_responses_api": True,
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 400)


class CleanInstallEmptyStateTests(unittest.TestCase):
    """干净安装（无用户配置）必须返回真实空态，不得合成默认供应商/地址/模型。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_root=Path(self._temp.name), openai_api_key="", openai_base_url="", openai_model="")
        self.settings.ensure_directories()
        self.database = Database(self.settings)
        self.database.initialize()
        self._database_patch = patch.object(main, "database", self.database)
        self._settings_patch = patch.object(main, "settings", self.settings)
        self._database_patch.start()
        self._settings_patch.start()
        self.addCleanup(self._settings_patch.stop)
        self.addCleanup(self._database_patch.stop)
        self.addCleanup(self._temp.cleanup)
        if sys.platform == "linux":
            class MemorySecretStore:
                def __init__(self): self.values = {}
                def put(self, reference, value): self.values[reference] = value
                def get(self, reference): return self.values[reference]
            secrets = patch("app.services.agents.config.secret_store_for", return_value=MemorySecretStore())
            secrets.start()
            self.addCleanup(secrets.stop)
        self.client = TestClient(main.app)

    def test_no_user_config_returns_zero_providers_and_models(self) -> None:
        body = self.client.get("/api/model-config").json()
        self.assertEqual(body["providers"], [])
        self.assertEqual(body["models"], [])
        self.assertEqual(body["base_url"], "")
        self.assertEqual(body["provider_name"], "")
        self.assertFalse(body["api_key_configured"])

    def test_health_and_settings_report_unconfigured(self) -> None:
        health = self.client.get("/api/health").json()
        self.assertFalse(health["ai_configured"])
        self.assertEqual(health["model"], "")
        settings = self.client.get("/api/settings").json()
        self.assertFalse(settings["ai_configured"])
        self.assertEqual(settings["openai_base_url"], "")
        self.assertEqual(settings["models"], [])

    def test_user_added_provider_is_returned(self) -> None:
        response = self.client.put(
            "/api/model-config",
            json={
                "reasoning_effort": "medium",
                "providers": [
                    {"name": "mine", "base_url": "https://mine.test/v1", "api_key": "k", "models": ["m-1"]},
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = self.client.get("/api/model-config").json()
        self.assertEqual(len(body["providers"]), 1)
        self.assertEqual(body["providers"][0]["base_url"], "https://mine.test/v1")
        self.assertEqual(body["models"], ["m-1"])
        self.assertTrue(body["api_key_configured"])

    def test_explicit_env_config_is_still_honored_in_open_source(self) -> None:
        # 开源版/开发：开发者显式设置 OPENAI_BASE_URL 时应继续可用。
        explicit = Settings(data_root=Path(self._temp.name), openai_base_url="https://dev.test/v1", openai_api_key="dev-k", openai_model="dev-m")
        with patch.object(main, "settings", explicit), patch.object(main, "database", self.database):
            body = self.client.get("/api/model-config").json()
            self.assertEqual(body["base_url"], "https://dev.test/v1")
            self.assertEqual(body["models"], ["dev-m"])


class OfficialEditionIsolationTests(unittest.TestCase):
    """官方版（MUMU_EDITION=official）忽略环境/.env 模型配置，干净安装为空。"""

    def test_official_settings_ignore_env_model_values(self) -> None:
        from app import config as config_module
        with patch.dict("os.environ", {
            "MUMU_EDITION": "official",
            "OPENAI_BASE_URL": "https://should-be-ignored.test/v1",
            "OPENAI_API_KEY": "sk-should-be-ignored",
            "OPENAI_MODEL": "ignored-model",
        }, clear=False):
            self.assertTrue(config_module.official_edition())
            settings = Settings()
            self.assertEqual(settings.openai_base_url, "")
            self.assertEqual(settings.openai_api_key, "")
            self.assertEqual(settings.openai_model, "")

    def test_official_env_file_skips_model_keys(self) -> None:
        from app import config as config_module
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = Path(temp_dir) / ".env"
            env_path.write_text(
                "OPENAI_BASE_URL=https://from-env-file.test/v1\nOPENAI_API_KEY=sk-from-env-file\nMUMU_OTHER=kept\n",
                encoding="utf-8",
            )
            with patch.dict("os.environ", {"MUMU_EDITION": "official"}, clear=False):
                for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "MUMU_OTHER"):
                    os.environ.pop(key, None)
                try:
                    config_module.load_env_file(env_path)
                    self.assertNotIn("OPENAI_BASE_URL", os.environ)
                    self.assertNotIn("OPENAI_API_KEY", os.environ)
                    self.assertEqual(os.environ.get("MUMU_OTHER"), "kept")
                finally:
                    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "MUMU_OTHER"):
                        os.environ.pop(key, None)

    def test_official_no_user_config_is_empty_even_with_env(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with patch.dict("os.environ", {
            "MUMU_EDITION": "official",
            "OPENAI_BASE_URL": "https://dev-machine.test/v1",
            "OPENAI_API_KEY": "sk-dev-machine",
            "OPENAI_MODEL": "dev-model",
        }, clear=False):
            settings = Settings(data_root=Path(temp.name))
            settings.ensure_directories()
            database = Database(settings)
            database.initialize()
            with patch.object(main, "database", database), patch.object(main, "settings", settings):
                client = TestClient(main.app)
                body = client.get("/api/model-config").json()
                self.assertEqual(body["providers"], [])
                self.assertEqual(body["models"], [])
                self.assertEqual(body["base_url"], "")
                self.assertFalse(body["api_key_configured"])


if __name__ == "__main__":
    unittest.main()
