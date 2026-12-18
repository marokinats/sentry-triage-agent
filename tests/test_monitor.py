"""Проверки сводки по запросам и обратной связи дежурного."""

import json
import unittest

from monitor import report


def ask(key, status=200, ms=10, version="A"):
    """Создаёт строку журнала Docker с одним запросом к агенту."""
    entry = dict(
        request_id=str(key), route="/ask", version=version, status=status, latency_ms=ms
    )
    if status == 200:
        entry.update(model_calls=4, input_tokens=100, output_tokens=20)
    return "api-1 | INFO: " + json.dumps(entry)


def vote(key, helpful):
    """Связывает оценку с разбором, который мог быть выполнен до смены версии."""
    return json.dumps(
        dict(
            route="/feedback", status=202, ask_id=str(key), helpful=helpful, version="B"
        )
    )


class MonitorTests(unittest.TestCase):
    """Проверяет расчёт метрик отдельно для каждой версии API."""

    def test_requests(self):
        """Отделяет ошибки ввода от сбоев сервиса и считает задержку успешных ответов."""
        lines = [
            "Запуск сервиса",
            '{"route": "/health", "status": 200}',
            ask(1),
            ask(2, ms=30),
            ask(3, 422),
            ask(4, 503),
            ask(5, 500, version="B"),
            vote(3, False),
            vote(42, True),
        ]
        stats = report(lines + lines)
        self.assertEqual(stats["A"]["statuses"], {200: 2, 422: 1, 503: 1})
        self.assertEqual(stats["A"]["error_5xx_rate"], 0.25)
        self.assertEqual(stats["A"]["median_ms"], 20)
        self.assertEqual(stats["A"]["p95_ms"], 30)
        self.assertEqual(stats["A"]["model_calls"], 8)
        self.assertEqual(stats["A"]["input_tokens"], 200)
        self.assertIsNone(stats["A"]["helpful_rate"])
        self.assertIsNone(stats["B"]["p95_ms"])

    def test_quality_window(self):
        """Проверяет границу 16 из 20, сдвиг окна и исправление отметки."""
        lines = []
        for i in range(21):
            lines.extend([ask(i), vote(i, i < 16)])
        self.assertEqual(report(lines[:38])["A"]["quality"], "insufficient_data")
        self.assertEqual(report(lines[:40])["A"]["quality"], "ok")
        stats = report(lines)["A"]
        self.assertEqual(stats["rated"], 20)
        self.assertEqual(stats["helpful_rate"], 0.75)
        self.assertEqual(stats["quality"], "investigate")
        lines.append(vote(20, True))
        self.assertEqual(report(lines)["A"]["quality"], "ok")
