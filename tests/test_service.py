"""Offline regression checks; never load personal config or call an upstream."""

import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        # Match Config.DATA_DIR, including Windows 8.3 path expansion.
        cls.root = Path(cls.directory.name).resolve()
        with patch.dict(os.environ, {"OCS2API_DATA_DIR": str(cls.root)}, clear=True):
            with patch("dotenv.load_dotenv"):
                cls.config = importlib.import_module("config")
                cls.service = importlib.import_module("app")
        cls.client = cls.service.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def setUp(self):
        self.service.Config._settings = dict(self.config.DEFAULT_SETTINGS)
        for key, value in self.config.DEFAULT_SETTINGS.items():
            setattr(self.service.Config, key.upper(), value)
        self.service.initialize_runtime()
        self.service.question_bank.clear()
        self.service.qa_records.clear()

    def test_empty_key_still_allows_console_and_health(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("OCS2API", response.get_data(as_text=True))
        self.assertIn("log-container", response.get_data(as_text=True))
        self.assertEqual(self.client.get("/api/health").json["status"], "ok")
        self.assertFalse(self.client.get("/api/config").json["api_key_configured"])

    def test_import_search_export_and_reload_without_upstream(self):
        record = {"question": "1 + 1?", "type": "single", "options": "1\n2", "answer": "2"}
        self.assertTrue(self.client.post("/api/question-bank/import", json=[record]).json["success"])
        upstream = Mock()
        with patch.object(self.service, "client", upstream):
            response = self.client.get("/api/search", query_string={
                "title": record["question"], "type": record["type"], "options": record["options"]
            })
        upstream.chat.completions.create.assert_not_called()
        self.assertEqual(response.json, {"code": 1, "question": record["question"], "answer": "2"})
        self.assertEqual(json.loads(self.client.get("/api/question-bank/export").data), [record])
        restored = self.service.QuestionBank(self.config.QUESTION_BANK_PATH)
        self.assertEqual(restored.find("1 + 1?", "single", "1\n2"), "2")
        self.assertIsNone(restored.find("1 + 1?", "single", "2\n1"))

    def test_upstream_answer_is_persisted_for_next_search(self):
        upstream = Mock()
        upstream.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="2"))]
        )
        with patch.object(self.service, "client", upstream):
            self.assertEqual(self.client.post("/api/search", json={"title": "1+1?"}).json["answer"], "2")
        self.service.cache.clear()
        self.assertEqual(self.client.get("/api/search?title=1%2B1?").json["answer"], "2")
        upstream.chat.completions.create.assert_called_once()
        self.assertEqual(self.service.QuestionBank(self.config.QUESTION_BANK_PATH).find("1+1?"), "2")

    def test_search_access_token(self):
        self.service.Config.ACCESS_TOKEN = "example-token"
        self.assertEqual(self.client.get("/api/search?title=test").status_code, 403)
        self.assertEqual(self.client.get("/api/search?title=test", headers={"X-Access-Token": "example-token"}).status_code, 200)

    def test_config_save_masks_key_and_preserves_blank_input(self):
        response = self.client.put("/api/config", json={"port": 5019, "openai_api_key": "example-key-1234"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["restart_required"])
        self.assertNotIn("example-key-1234", response.get_data(as_text=True))
        self.assertEqual(self.client.put("/api/config", json={"openai_api_key": ""}).status_code, 200)
        settings = json.loads(self.config.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(settings["port"], 5019)
        self.assertEqual(settings["openai_api_key"], "example-key-1234")

    def test_invalid_config_does_not_replace_saved_values(self):
        self.client.put("/api/config", json={"port": 5018})
        before = self.config.CONFIG_PATH.read_bytes()
        self.assertEqual(self.client.put("/api/config", json={"port": 65536}).status_code, 400)
        self.assertEqual(self.config.CONFIG_PATH.read_bytes(), before)

    def test_ocs_config_uses_request_port_and_placeholders(self):
        entry = self.client.get("/api/ocs-config", base_url="http://localhost:5027").json[0]
        self.assertEqual(entry["name"], "OCS2API")
        self.assertEqual(entry["url"], "http://localhost:5027/api/search")
        self.assertEqual(entry["method"], "post")
        self.assertEqual(entry["type"], "GM_xmlhttpRequest")
        self.assertEqual(
            entry["data"],
            {
                "title": "${title}",
                "type": "${type}",
                "options": "${options}",
                "suggestion_title": "${suggestion_title}",
                "suggestion_options": "${suggestion_options}",
                "images": {"handler": "return (env) => env.images || []"},
            },
        )
        self.assertNotIn("headers", entry)

    def test_multimodal_search_uses_vision_model_caches_by_image_hash_and_skips_disk_bank(self):
        img_a = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2d8AAAAASUVORK5CYII="
        img_b = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR42mNk+M8AAAICAQB7G1uDAAAAAElFTkSuQmCC"
        self.service.question_bank.upsert("求极限", "completion", "", "text-only-answer")
        self.service.Config.OPENAI_MODEL = "deepseek-chat"
        self.service.Config.VISION_MODEL = "gpt-4o"

        upstream = Mock()
        upstream.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="42"))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="99"))]),
        ]
        with patch.object(self.service, "client", upstream):
            res1 = self.client.post(
                "/api/search",
                json={
                    "title": "求极限",
                    "type": "completion",
                    "suggestion_title": "求极限 [图片1]",
                    "images": [img_a],
                },
            ).json
            res2 = self.client.post(
                "/api/search",
                json={
                    "title": "求极限",
                    "type": "completion",
                    "suggestion_title": "求极限 [图片1]",
                    "images": [img_a],
                },
            ).json
            res3 = self.client.post(
                "/api/search",
                json={
                    "title": "求极限",
                    "type": "completion",
                    "suggestion_title": "求极限 [图片1]",
                    "images": [img_b],
                },
            ).json

        self.assertEqual(res1["answer"], "42")
        self.assertEqual(res2["answer"], "42")
        self.assertEqual(res3["answer"], "99")
        self.assertEqual(upstream.chat.completions.create.call_count, 2)
        first_call = upstream.chat.completions.create.call_args_list[0].kwargs
        self.assertEqual(first_call["model"], "gpt-4o")
        user_content = first_call["messages"][1]["content"]
        self.assertIsInstance(user_content, list)
        self.assertTrue(any(part.get("type") == "image_url" and part["image_url"]["url"] == img_a for part in user_content))
        # Image questions must NOT be persisted to disk or overwrite the text bank entry.
        bank_records = self.service.QuestionBank(self.config.QUESTION_BANK_PATH).snapshot()
        self.assertEqual(len(bank_records), 1)
        self.assertEqual(bank_records[0]["answer"], "text-only-answer")

    def test_multimodal_falls_back_to_main_model_and_supports_image_only_question(self):
        img_a = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2d8AAAAASUVORK5CYII="
        self.service.Config.OPENAI_MODEL = "gpt-4o-mini"
        self.service.Config.VISION_MODEL = ""
        upstream = Mock()
        upstream.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="A"))]
        )
        with patch.object(self.service, "client", upstream):
            response = self.client.post("/api/search", json={"title": "", "images": [img_a]}).json
        self.assertEqual(response["code"], 1)
        self.assertEqual(response["answer"], "A")
        self.assertEqual(upstream.chat.completions.create.call_args.kwargs["model"], "gpt-4o-mini")

    def test_multimodal_rejects_invalid_and_excessive_images_and_reports_unsupported_model(self):
        img_a = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2d8AAAAASUVORK5CYII="
        upstream = Mock()
        with patch.object(self.service, "client", upstream):
            bad = self.client.post("/api/search", json={"title": "t", "images": ["not-valid"]}).json
            too_many = self.client.post("/api/search", json={"title": "t", "images": [img_a] * 9}).json
        self.assertEqual(bad["code"], 0)
        self.assertEqual(too_many["code"], 0)
        upstream.chat.completions.create.assert_not_called()

        upstream.chat.completions.create.side_effect = RuntimeError("Invalid parameter: image_url is not supported by this model")
        with patch.object(self.service, "client", upstream):
            unsupported = self.client.post("/api/search", json={"title": "t", "images": [img_a]}).json
        self.assertEqual(unsupported["code"], 0)
        self.assertIn("不支持图片输入", unsupported["msg"])

    def test_config_saves_vision_model(self):
        response = self.client.put("/api/config", json={"vision_model": "gpt-4o"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["config"]["vision_model"], "gpt-4o")
        self.assertEqual(self.client.get("/api/status").json["effective_vision_model"], "gpt-4o")

    def test_ocs_config_includes_token_only_when_requested_locally_or_authenticated(self):
        self.service.Config.ACCESS_TOKEN = "local-secret-token"
        default_entry = self.client.get("/api/ocs-config").json[0]
        self.assertNotIn("headers", default_entry)

        local_entry = self.client.get(
            "/api/ocs-config?include_token=1",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        ).json[0]
        self.assertEqual(local_entry["headers"], {"X-Access-Token": "local-secret-token"})

        remote_entry = self.client.get(
            "/api/ocs-config?include_token=1",
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        ).json[0]
        self.assertNotIn("headers", remote_entry)

        remote_authed_entry = self.client.get(
            "/api/ocs-config?include_token=1",
            headers={"X-Access-Token": "local-secret-token"},
            environ_base={"REMOTE_ADDR": "192.168.1.50"},
        ).json[0]
        self.assertEqual(remote_authed_entry["headers"], {"X-Access-Token": "local-secret-token"})

    def test_private_network_preflight_header(self):
        response = self.client.options(
            "/api/search",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(response.headers.get("Access-Control-Allow-Private-Network"), "true")

    def test_logs_are_bounded_newest_first_and_exclude_http_polling_noise(self):
        self.client.post("/api/logs/clear")
        for index in range(350):
            self.service.append_runtime_log("test record %d" % index)
        logs = self.client.get("/api/logs?limit=999").json["logs"]
        self.assertEqual(len(logs), 300)
        self.assertEqual(logs[0]["message"], "test record 349")
        self.assertEqual(logs[-1]["message"], "test record 50")
        self.assertIn("timestamp", logs[0])
        self.client.post("/api/logs/clear")
        # Polling status/logs must not inject Werkzeug HTTP access logs into runtime_logs.
        self.client.get("/api/status")
        self.client.get("/api/logs")
        after_clear = self.client.get("/api/logs").json["logs"]
        self.assertEqual(len(after_clear), 1)
        self.assertEqual(after_clear[0]["message"], "运行日志已清空")

    def test_upstream_log_is_single_row_with_tokens_and_duration(self):
        self.client.post("/api/logs/clear")
        upstream = Mock()
        upstream.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="北京"))],
            usage=SimpleNamespace(prompt_tokens=120, completion_tokens=8),
        )
        with patch.object(self.service, "client", upstream):
            self.assertEqual(self.client.post("/api/search", json={"title": "中国首都"}).json["answer"], "北京")
        logs = self.client.get("/api/logs").json["logs"]
        qa_logs = [item for item in logs if item.get("category") == "upstream"]
        self.assertEqual(len(qa_logs), 1)
        detail = qa_logs[0]["detail"]
        self.assertEqual(detail["prompt_tokens"], 120)
        self.assertEqual(detail["completion_tokens"], 8)
        self.assertGreaterEqual(detail["duration_ms"], 1)

    def test_import_rejects_non_array(self):
        self.assertEqual(self.client.post("/api/question-bank/import", json="invalid").status_code, 400)

    def test_container_data_path_is_separate_from_resources(self):
        self.assertEqual(self.config.DATA_DIR, self.root)
        self.assertNotEqual(self.config.DATA_DIR, self.config.APP_DIR)


if __name__ == "__main__":
    unittest.main()
