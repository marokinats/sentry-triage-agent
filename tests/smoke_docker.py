"""Проверка изоляции контейнера и разбора DEMO-2 с локальной моделью."""

import json
import os
from pathlib import Path
import unittest

import httpx


class DockerSmokeTests(unittest.TestCase):
    """Проверки для запущенного контейнера FastAPI."""

    def test_isolation(self):
        """Проверяет права процесса, защиту кода и отсутствие закрытых данных."""
        self.assertNotEqual(os.geteuid(), 0)
        self.assertTrue(os.statvfs("/app").f_flag & os.ST_RDONLY)
        for name in (".env", ".git", ".venv", "artifacts", "/var/run/docker.sock"):
            self.assertFalse(Path(name).exists(), name)

    def test_ask(self):
        """Сверяет ответ Agent+Tools с черновиком, записанным в том Docker."""
        with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False) as api:
            self.assertEqual(
                api.get("/health").raise_for_status().json(), {"status": "ok"}
            )
            version = api.get("/version").raise_for_status().json()
            response = api.post("/ask", json={"issue_key": "DEMO-2"}, timeout=180)
            answer = response.raise_for_status().json()

        self.assertEqual(answer["issue_key"], "DEMO-2")
        self.assertEqual(answer["version"], version["version"])
        self.assertEqual(answer["request_id"], response.headers["X-Request-ID"])
        self.assertTrue(answer["comment"].strip())
        draft = json.loads(Path(".runtime/agent/DEMO-2.json").read_text())
        self.assertEqual(draft["request_id"], answer["request_id"])
        self.assertEqual(draft["comment"], answer["comment"])
        print(f'Версия {answer["version"]}, запрос {answer["request_id"]}')


if __name__ == "__main__":
    unittest.main(verbosity=2)
