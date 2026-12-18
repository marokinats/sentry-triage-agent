"""Проверки HTTP-интерфейса без запуска Ollama."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api import app
from triage.ollama import MODEL, OllamaError, OllamaUnavailable


class ApiTests(unittest.TestCase):
    """Проверяет входные данные, сохранение комментариев и обработку сбоев."""

    def setUp(self):
        """Изолирует черновики тестов от локальных разборов."""
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.drafts = Path(directory)
        self.enterContext(patch("api.DRAFT_DIR", self.drafts))
        self.client = self.enterContext(TestClient(app))

    @patch("triage.ollama.generate")
    def test_health_and_version(self, model):
        """Проверяет доступность сервиса и описание выбранного режима без модели."""
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        version = self.client.get("/version").json()
        self.assertEqual(version["mode"], "Agent+Tools")
        self.assertEqual(version["model"], MODEL)
        self.assertRegex(version["version"], r"^[0-9a-f]{12}$")
        model.assert_not_called()

    @patch("triage.ollama.generate")
    def test_ask_saves_draft_and_logs_metrics(self, model):
        """Сверяет ответ с черновиком и журналом при повторе одной задачи."""
        usage = {
            "model_digest": "test",
            "input_tokens": 10,
            "output_tokens": 5,
            "latency_ms": 15,
        }
        model.side_effect = [
            ({"action": "finish"}, usage),
            ({"probe": "trace"}, usage),
        ] * 2
        ids = set()
        for _ in range(2):
            with self.assertLogs("uvicorn.error", level="INFO") as logs:
                response = self.client.post("/ask", json={"issue_key": "DEMO-9"})
            self.assertEqual(response.status_code, 200)
            answer = response.json()
            ids.add(answer["request_id"])
            self.assertEqual(answer["request_id"], response.headers["X-Request-ID"])
            self.assertEqual(
                answer["version"], self.client.get("/version").json()["version"]
            )
            draft = json.loads((self.drafts / "DEMO-9.json").read_text())
            self.assertEqual(answer, {k: draft[k] for k in answer})
            self.assertIn("трассу", answer["comment"])
            entry = json.loads(logs.records[0].getMessage())
            self.assertEqual(entry["request_id"], answer["request_id"])
            self.assertEqual(entry["version"], answer["version"])
            self.assertEqual(entry["model_calls"], 2)
            self.assertTrue(entry["timestamp"].endswith("+00:00"))
            self.assertEqual(entry["input_tokens"], 20)
            self.assertEqual(entry["output_tokens"], 10)
            self.assertGreaterEqual(entry["latency_ms"], 0)
            self.assertNotIn("DEMO-9", logs.output[0])
        self.assertEqual(len(ids), 2)
        self.assertEqual(list(self.drafts.iterdir()), [self.drafts / "DEMO-9.json"])

    @patch("triage.ollama.generate")
    def test_invalid_input_skips_model(self, model):
        """Проверяет отказ до генерации для пустого тела, неверного ключа и неполной задачи."""
        for value in (
            None,
            {},
            {"issue_key": " "},
            {"issue_key": "../secret"},
            {"issue_key": "DEMO-17"},
            {"issue_key": "DEMO-999"},
        ):
            with self.subTest(value=value), self.assertLogs(
                "uvicorn.error", level="INFO"
            ) as logs:
                response = self.client.post("/ask", json=value)
                self.assertEqual(response.status_code, 422)
                self.assertIn("X-Request-ID", response.headers)
                self.assertNotIn("secret", logs.output[0])
                self.assertNotIn("secret", response.text)
        model.assert_not_called()
        self.assertFalse(list(self.drafts.iterdir()))

    @patch("triage.ollama.generate")
    def test_model_errors(self, model):
        """Различает недоступную модель и ответ, который агент не смог проверить."""
        for error, status in [
            (OllamaUnavailable("Нет связи с Ollama."), 503),
            (OllamaError("Неверный ответ."), 502),
        ]:
            with self.subTest(status=status):
                model.side_effect = error
                response = self.client.post("/ask", json={"issue_key": "DEMO-2"})
                self.assertEqual(response.status_code, status)
                self.assertIn("detail", response.json())
                self.assertNotIn("Traceback", response.text)
        self.assertFalse(list(self.drafts.iterdir()))

    @patch("triage.ollama.generate")
    def test_feedback(self, model):
        """Сохраняет оценку по идентификатору без текста, дополнительных полей и вызова модели."""
        vote = {"request_id": "a" * 32, "helpful": True}
        with self.assertLogs("uvicorn.error", level="INFO") as logs:
            response = self.client.post("/feedback", json=vote)
        self.assertEqual(response.status_code, 202)
        event = json.loads(logs.records[0].getMessage())
        self.assertEqual(event["ask_id"], vote["request_id"])
        self.assertTrue(event["helpful"])
        self.assertEqual(event["request_id"], response.headers["X-Request-ID"])
        self.assertNotEqual(event["request_id"], event["ask_id"])
        for invalid in (
            {"request_id": "secret"},
            {"note": "secret"},
            {"helpful": "true"},
        ):
            with self.assertLogs("uvicorn.error", level="INFO") as logs:
                response = self.client.post("/feedback", json=vote | invalid)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("secret", logs.output[0] + response.text)
            self.assertNotIn("ask_id", logs.output[0])
        model.assert_not_called()
