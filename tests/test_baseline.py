"""Проверки Baseline, сохранения ответа и ошибок Ollama."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from triage.baseline import run_baseline
from triage.draft import save_draft
from triage.fixtures import FixtureError, load_case
from triage.ollama import MODEL, OllamaError, generate


def model_reply():
    """Имитирует полный ответ Ollama для автономной проверки клиента."""
    return {
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 146,
        "eval_count": 50,
        "message": {
            "content": json.dumps(
                {
                    "confidence": "insufficient",
                    "observation": "Ошибка при отрисовке панели.",
                    "hypothesis": "Возможно, данные панели ещё загружаются.",
                    "next_step": "Проверить состояние непосредственно перед отрисовкой.",
                }
            )
        },
    }


class BaselineTests(unittest.TestCase):
    """Проверки Baseline и обработки ошибок локальной модели."""

    @patch("triage.ollama._request")
    def test_one_generation_only_sees_ticket_and_latest_event(self, request):
        """Проверяет состав единственного запроса, метрики и обновление черновика без дубликата."""
        request.side_effect = [
            {"models": [{"name": MODEL, "digest": "test-digest"}]},
            model_reply(),
        ]
        case = load_case("DEMO-1")
        case["events"].reverse()
        with patch("triage.baseline.load_case", return_value=case):
            result = run_baseline("DEMO-1", 22)
        self.assertEqual(
            [c.args[0] for c in request.call_args_list], ["/api/tags", "/api/chat"]
        )
        payload = request.call_args_list[-1].args[1]
        context = json.loads(payload["messages"][1]["content"])
        self.assertEqual(set(context), {"issue_key", "summary", "description", "event"})
        self.assertEqual(
            set(context["event"]), {"id", "time", "error", "release", "frame"}
        )
        self.assertEqual(context["event"]["id"], case["events"][1]["eventID"])
        self.assertEqual(context["event"]["frame"]["filename"], "actions.ts")
        self.assertEqual(payload["options"]["seed"], 22)
        self.assertFalse(payload["stream"])
        self.assertEqual(result["metrics"]["input_tokens"], 146)
        self.assertEqual(result["metrics"]["output_tokens"], 50)
        self.assertEqual(result["metrics"]["model_digest"], "test-digest")
        self.assertEqual(result["mode"], "Baseline")
        self.assertIn(result["event_id"], result["comment"])

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            first = save_draft(result, folder)
            updated = dict(result, run_id="second")
            self.assertEqual(save_draft(updated, folder), first)
            self.assertEqual(list(folder.iterdir()), [first])
            self.assertEqual(json.loads(first.read_text()), updated)

    @patch("triage.ollama._request", return_value={"models": []})
    def test_missing_model_gives_install_command(self, request):
        """Проверяет подсказку для загрузки отсутствующей модели."""
        with self.assertRaisesRegex(OllamaError, "ollama pull qwen3:8b"):
            run_baseline("DEMO-9")
        request.assert_called_once_with("/api/tags")

    @patch("triage.baseline.generate")
    def test_empty_group_skips_model(self, model):
        """Проверяет, что Baseline пропускает вызов модели для пустой группы событий."""
        case = load_case("DEMO-1")
        case["events"] = []
        with patch("triage.baseline.load_case", return_value=case), self.assertRaises(
            FixtureError
        ):
            run_baseline("DEMO-1")
        model.assert_not_called()

    @patch("triage.ollama._request")
    def test_truncated_or_malformed_generation_is_rejected(self, request):
        """Проверяет отказ при обрезанном ответе, неверном JSON или отсутствии метрик."""
        for change in (
            {"done_reason": "length"},
            {"message": {"content": "{}"}},
            {"message": {"content": "invalid"}},
            {"eval_count": None},
        ):
            with self.subTest(change=change):
                request.side_effect = [
                    {"models": [{"name": MODEL, "digest": "test-digest"}]},
                    model_reply() | change,
                ]
                with self.assertRaises(OllamaError):
                    run_baseline("DEMO-9")

    @patch("triage.ollama.HTTPConnection")
    def test_local_server_unavailable(self, connection):
        """Проверяет адрес Ollama и закрытие соединения при отказе на хосте и в Docker."""
        connection.return_value.request.side_effect = ConnectionRefusedError()
        for settings, host in [
            ({}, "127.0.0.1"),
            ({"TRIAGE_OLLAMA_HOST": "host.docker.internal"}, "host.docker.internal"),
        ]:
            with self.subTest(host=host), patch.dict(os.environ, settings, clear=True):
                connection.reset_mock()
                with self.assertRaisesRegex(OllamaError, "ollama serve"):
                    generate([], {}, 11)
                connection.assert_called_once_with(host, 11434, timeout=180)
                connection.return_value.close.assert_called_once()

    def test_cli_preview_still_runs_offline(self):
        """Проверяет просмотр стека из терминала без локальной модели."""
        cmd = subprocess.run(
            [sys.executable, "-m", "triage", "DEMO-1"], capture_output=True, text=True
        )
        self.assertEqual(cmd.returncode, 0)
        self.assertIn("actions.ts:18", cmd.stdout)


if __name__ == "__main__":
    unittest.main()
