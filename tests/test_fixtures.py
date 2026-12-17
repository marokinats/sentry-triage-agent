"""Проверки загрузки данных Jira и Sentry."""

import json
import tempfile
import unittest
from pathlib import Path

from triage.fixtures import FixtureError, app_frame, load_case, sentry_group


class FixtureTests(unittest.TestCase):
    """Проверки загрузки задач, ссылок и кадров стека."""

    def test_frontend_event_points_to_application_code(self):
        """Проверяет выбор кадра приложения в браузерной ошибке."""
        case = load_case("DEMO-1")
        self.assertEqual(case["jira"]["key"], "DEMO-1")
        self.assertEqual(len(case["events"]), 2)
        self.assertEqual(app_frame(case["events"][0])["filename"], "actions.ts")

    def test_backend_example(self):
        """Проверяет чтение имени серверной функции и версии сервиса."""
        case = load_case("DEMO-9")
        self.assertEqual(app_frame(case["events"][0])["function"], "send_request")
        self.assertEqual(case["events"][0]["release"]["version"], "service-1.5.0")

    def test_missing_frame(self):
        """Проверяет разбор события без прикладного кадра стека."""
        self.assertIsNone(app_frame({"entries": []}))

    def test_jira_markup_and_query_parameters(self):
        """Проверяет извлечение номера группы из ссылки с разметкой Jira и параметрами."""
        base = "https://sentry.example.test"
        self.assertEqual(
            sentry_group(f"[Issue|{base}/issues/124/?ref=alert]", base), "124"
        )

    def test_unknown_host_or_missing_link(self):
        """Проверяет отклонение ссылок на другой сервер и задач без ссылки."""
        for text in ("Ссылка пока отсутствует", "https://other.example/issues/124/"):
            with self.subTest(text=text), self.assertRaises(FixtureError):
                sentry_group(text, "https://sentry.example.test")

    def test_unknown_or_invalid_key(self):
        """Проверяет отказ для отсутствующей задачи и для пути вместо ключа."""
        for key in ("../DEMO-1", "DEMO-9000"):
            with self.subTest(key=key), self.assertRaises(FixtureError):
                load_case(key)

    def test_mixed_groups_are_rejected(self):
        """Проверяет отклонение события из чужой группы Sentry."""
        case = load_case("DEMO-1")
        case["events"][0]["groupID"] = "99999"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "DEMO-1.json").write_text(json.dumps(case))
            with self.assertRaisesRegex(FixtureError, "другой группы"):
                load_case("DEMO-1", directory)
