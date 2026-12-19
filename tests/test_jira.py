"""Проверки локальной интеграции без обращений к сети, Связке ключей и LLM."""

import base64
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import tomllib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

from triage import forgejo, jira, ollama, sentry
from triage.__main__ import main
from triage.agent import run_agent

CONFIG = """\
jira = "https://jira.example.org"
sentry = "https://sentry.example.org"
organization = "org"
forgejo = "https://git.example.org"
login = "example"
clones = "/unused"

[repos]
app = "team/app"
"""
FIELDS = dict(
    created="2026-10-20T13:00:00+03:00",
    summary="TypeError",
    description="https://sentry.example.org/organizations/org/issues/17/",
)
EVENT = dict(
    groupID="17",
    eventID="e" * 32,
    dateCreated="2026-10-20T09:55:00Z",
    release={"version": "app@1.2"},
    title="TypeError",
    user={"name": "PRIVATE"},
    entries=[
        {
            "type": "exception",
            "data": {
                "values": [
                    {
                        "stacktrace": {
                            "frames": [
                                {
                                    "filename": "app/./src/Card.tsx",
                                    "lineNo": 2,
                                    "inApp": True,
                                    "vars": {"input": "PRIVATE"},
                                }
                            ]
                        }
                    }
                ]
            },
        }
    ],
)
SHA = "a" * 40


class JiraTests(TestCase):
    """Проверяет чтение задачи, выбор сборки и локальное сохранение комментария."""

    def setUp(self):
        """Подменяет доступы и сетевые запросы, изолирует каталог вывода."""
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(jira, "RUNTIME", self.root))
        (self.root / "jira.toml").write_text(CONFIG)
        self.config = tomllib.loads(CONFIG)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "TRIAGE_OLLAMA_HOST": "127.0.0.1",
                    "JIRA_TOKEN": "jira-test",
                    "SENTRY_AUTH_TOKEN": "sentry-test",
                },
            )
        )
        self.http = self.enterContext(patch.object(httpx, "get"))
        self.http.side_effect = [
            httpx.Response(200, json={"key": "TASK-9", "fields": FIELDS}),
            httpx.Response(200, json=[EVENT]),
        ]
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.preflight = self.enterContext(patch.object(ollama, "_request"))
        self.preflight.side_effect = [
            {"models": [{"name": ollama.MODEL, "digest": "test"}]},
            {},
        ]
        self.model = self.enterContext(patch.object(ollama, "generate"))
        self.api = self.enterContext(patch.object(forgejo, "api"))
        self.usage = dict(
            model_digest="test", input_tokens=10, output_tokens=2, latency_ms=4
        )

    def test_jira_cli(self):
        """Сверяет порядок обращений к модели и Forgejo и сохранение одного черновика."""
        calls = Mock()
        calls.attach_mock(self.model, "model")
        calls.attach_mock(self.api, "forgejo")
        self.api.side_effect = [
            {"name": "1.2", "commit": {"sha": SHA}},
            {
                "type": "file",
                "path": "src/Card.tsx",
                "content": base64.b64encode(
                    b"// test\nreturn rows.map(render)"
                ).decode(),
            },
        ]
        target = "source/app@1.2/src/Card.tsx"
        finding = dict(
            observation="Сбой",
            hypothesis="Тип",
            next_step="Сверить контракт",
            confidence="insufficient",
            target=target,
            regression_test="Открыть карточку",
            evidence=[target],
        )
        self.model.side_effect = [
            ({"action": "compare_events"}, self.usage),
            ({"action": "read_release_sources"}, self.usage),
            ({"action": "finish"}, self.usage),
            (finding, self.usage),
        ]
        with patch(
            "sys.argv",
            ["triage", "task-9", "--agent", "--source", "jira", "--seed", "22"],
        ):
            main()
        self.assertEqual(
            [name for name, _, _ in calls.mock_calls],
            ["model", "model", "forgejo", "forgejo", "model", "model"],
        )
        requests = [call.args[0][1]["content"] for call in self.model.call_args_list]
        self.assertNotIn("rows.map", requests[1])
        self.assertIn("rows.map", requests[2])
        self.assertTrue(all(call.args[2] == 22 for call in self.model.call_args_list))
        self.assertIn("summary/" + EVENT["eventID"], requests[1])
        issue, events = self.http.call_args_list
        self.assertEqual(
            issue.args[0], "https://jira.example.org/rest/api/2/issue/TASK-9"
        )
        self.assertEqual(
            issue.kwargs["params"], {"fields": "summary,description,created"}
        )
        self.assertEqual(issue.kwargs["headers"]["Authorization"], "Bearer jira-test")
        self.assertEqual(
            events.kwargs["headers"]["Authorization"], "Bearer sentry-test"
        )
        self.assertIn(f"?ref={SHA}", self.api.call_args.args[1])
        folder = self.root / "jira"
        dest = folder / "TASK-9.md"
        self.assertEqual(list(folder.iterdir()), [dest])
        text = dest.read_text()
        self.assertIn(f"/src/commit/{SHA}/src/Card.tsx", text)
        self.assertIn(EVENT["eventID"], text)
        self.assertNotIn("rows.map", text)
        for secret in ("jira-test", "sentry-test", "PRIVATE"):
            self.assertNotIn(secret, text + str(requests))

    def test_no_code_without_agent_request(self):
        """Сравнение событий, действия пользователя и завершение не обращаются к Forgejo."""
        self.model.side_effect = [
            ({"action": "compare_events"}, self.usage),
            ({"action": "read_breadcrumbs"}, self.usage),
            ({"action": "finish"}, self.usage),
            ({"artifact": "source"}, self.usage),
        ]
        with patch.object(forgejo, "snippets") as fetch:
            result = run_agent("TASK-9", source="jira")
        fetch.assert_not_called()
        self.api.assert_not_called()
        self.assertEqual(
            [s["action"] for s in result["trace"]],
            ["compare_events", "read_breadcrumbs", "finish", "report"],
        )
        self.assertEqual(result["finding"]["confidence"], "insufficient")

    def test_finish_skips_forgejo(self):
        """Если агент сразу завершает сбор, он не проверяет даже тег в Forgejo."""
        self.model.side_effect = [
            ({"action": "finish"}, self.usage),
            ({"artifact": "source"}, self.usage),
        ]
        result = run_agent("TASK-9", source="jira")
        self.api.assert_not_called()
        self.assertEqual(
            [step["action"] for step in result["trace"]], ["finish", "report"]
        )

    def test_missing_tag(self):
        """При отсутствии точного тега инструмент не возвращает код другой версии."""
        self.api.return_value = None
        self.model.side_effect = [
            ({"action": "read_release_sources"}, self.usage),
            ({"action": "finish"}, self.usage),
            ({"artifact": "source"}, self.usage),
        ]
        result = run_agent("TASK-9", source="jira")
        self.api.assert_called_once_with("team/app", "tags/1.2", self.config)
        self.assertEqual(result["trace"][0]["returned"], [])
        self.assertEqual(result["finding"]["target"], "need_more_evidence")

    def test_local_sources_stay_offline(self):
        """По умолчанию агент получает код из локального примера, даже при наличии токенов."""
        self.model.side_effect = [
            ({"action": "read_release_sources"}, self.usage),
            ({"action": "finish"}, self.usage),
            ({"probe": "trace"}, self.usage),
        ]
        result = run_agent("DEMO-9")
        self.assertTrue(result["trace"][0]["returned"])
        self.http.assert_not_called()
        self.api.assert_not_called()
        self.preflight.assert_not_called()

    def test_invalid_source(self):
        """Не подменяет неизвестный источник локальным примером и не запускает Baseline по сети."""
        with self.assertRaises(ValueError):
            run_agent("TASK-9", source="other")
        with patch(
            "sys.argv", ["triage", "TASK-9", "--baseline", "--source", "jira"]
        ), self.assertRaises(SystemExit) as error:
            main()
        self.assertEqual(error.exception.code, 2)
        self.http.assert_not_called()
        self.model.assert_not_called()

    def test_failed_run_preserves_previous_comment(self):
        """При сбое источника сохраняет предыдущий черновик без перезаписи."""
        dest = self.root / "jira" / "TASK-9.md"
        dest.parent.mkdir()
        dest.write_text("Сохранённый разбор")
        self.http.side_effect = [httpx.Response(403)]
        with patch(
            "sys.argv", ["triage", "TASK-9", "--agent", "--source", "jira"]
        ), self.assertRaises(SystemExit) as error:
            main()
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(dest.read_text(), "Сохранённый разбор")
        self.api.assert_not_called()

    def test_required_jira_token(self):
        """Без токена выполнение прерывается до обращения к сервисам и модели."""
        os.environ.pop("JIRA_TOKEN")
        with self.assertRaisesRegex(ValueError, "JIRA_TOKEN"):
            run_agent("TASK-9", source="jira")
        self.http.assert_not_called()
        self.preflight.assert_not_called()
        self.assertFalse((self.root / "jira").exists())

    def test_wrong_event(self):
        """Отклоняет чужую группу и данные, появившиеся после создания задачи."""
        for row in [
            dict(EVENT, groupID="18"),
            dict(EVENT, dateCreated="2026-10-20T10:01:00Z"),
        ]:
            with self.assertRaises(ValueError):
                self.http.side_effect = [httpx.Response(200, json=[row])]
                sentry.load_events(FIELDS, self.config)

    def test_access_error(self):
        """Не пишет токен и содержимое ответа при отказе в доступе."""
        self.http.side_effect = [httpx.Response(403, text="PRIVATE")]
        with self.assertRaisesRegex(ValueError, "403") as err:
            sentry.load_events(FIELDS, self.config)
        self.assertNotIn("PRIVATE", str(err.exception))
        self.assertFalse(self.http.call_args.kwargs["follow_redirects"])

    def test_only_local_model(self):
        """Блокирует облачную модель до обращения к Jira."""
        self.preflight.side_effect = [
            {"models": [{"name": ollama.MODEL, "digest": "test"}]},
            {"remote_host": "example.org"},
        ]
        with self.assertRaisesRegex(ValueError, "Облачные"):
            run_agent("TASK-9", source="jira")
        self.http.assert_not_called()

    def test_missing_release(self):
        """Если релиз неизвестен, не читает основную ветку."""
        self.assertEqual(
            forgejo.snippets({"release": "app@master"}, FIELDS, self.config), ({}, None)
        )
        self.api.assert_not_called()
        self.assertIsNone(forgejo.source_path("src/../../bad.py", "app"))

    def test_validation(self):
        """Проверяет направление валидации без передачи самого значения."""
        error = {
            "type": "ResponseValidationError",
            "value": "{'type':'string_type','loc': ('response', 'itemId'), 'input': 1234}",
        }
        result = sentry.validation(error, "")
        self.assertIn("response.itemId", result)
        self.assertIn("целое число", result)
        self.assertNotIn("1234", result)
