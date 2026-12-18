"""Проверки локального выпуска на сохранённых ответах без Airflow и Ollama."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import pipeline
from eval.run import sha


class PipelineTests(unittest.TestCase):
    """Проверяет содержимое выпуска, повторную сборку и блокировку."""

    def setUp(self):
        """Изолирует тестовые выпуски от файлов пользователя."""
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("pipeline.OUTPUT", self.output))

    def test_publish_and_repeat(self):
        """Сверяет отчёт в ZIP с проверкой и исключает перезапись при повторе."""
        report = pipeline.evaluate(pipeline.prepare("agent"))
        first = pipeline.publish(pipeline.validate(report))
        path = self.output / first["file"]
        self.assertFalse(first["reused"])
        self.assertEqual(path.name, f"agent-{sha(path.read_bytes())}.zip")
        with ZipFile(path) as archive:
            self.assertEqual(json.loads(archive.read("release.json")), report)
            for name in (
                "api.py",
                "requirements.txt",
                "triage/agent.py",
                "demo/cases/DEMO-2.json",
            ):
                self.assertIn(name, archive.namelist())
            self.assertNotIn("artifacts/eval/runs.jsonl", archive.namelist())
        before = path.stat().st_mtime_ns
        repeat = pipeline.publish(pipeline.validate(report))
        self.assertEqual(repeat, {"file": path.name, "reused": True})
        self.assertEqual(path.stat().st_mtime_ns, before)
        self.assertEqual(list(self.output.iterdir()), [path])

    def test_block_baseline(self):
        """Проверяет, что низкое качество Baseline останавливает выпуск."""
        report = pipeline.evaluate(pipeline.prepare("baseline"))
        with self.assertRaisesRegex(ValueError, "Выпуск заблокирован"):
            pipeline.validate(report)
        with self.assertRaises(ValueError):
            pipeline.publish(report)
        self.assertFalse(list(self.output.iterdir()))

    def test_stale_inputs(self):
        """Блокирует сборку, если проверка относится к другому коду API."""
        report = pipeline.validate(pipeline.evaluate(pipeline.prepare("agent")))
        report["inputs"]["api_sha256"] = "outdated"
        with self.assertRaisesRegex(ValueError, "Входы изменились"):
            pipeline.publish(report)
        self.assertFalse(list(self.output.iterdir()))
