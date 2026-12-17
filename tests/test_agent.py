"""Проверки цикла, доступных свидетельств и выбора следующего шага."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from triage.__main__ import main
from triage.agent import read_tool, run_agent
from triage.fixtures import incident_input, load_case
from triage.ollama import OllamaError


def usage():
    """Возвращает фиксированные метрики одного вызова для проверки их суммирования."""
    return {
        "model": "test",
        "model_digest": "test-digest",
        "options": {"seed": 11},
        "input_tokens": 10,
        "output_tokens": 5,
        "latency_ms": 15,
    }


def finding(*refs):
    """Формирует тестовый ответ со ссылками на указанные свидетельства."""
    return {
        "observation": "Ошибка обработки карточки.",
        "hypothesis": "Конфликт с типом поля.",
        "next_step": "Проверить контракт.",
        "confidence": "insufficient",
        "target": "need_more_evidence",
        "regression_test": "Открыть обе карточки.",
        "evidence": list(refs),
    }


class AgentTests(unittest.TestCase):
    """Проверки решений Agent+Tools с управляемыми ответами модели."""

    @patch("triage.ollama.generate")
    def test_tools_are_selected_by_model_and_results_reach_next_step(self, model):
        """Проверяет, что выбор модели открывает исходник, а следующий шаг получает его содержимое."""
        source = "source/profile-0.8.2/profile_card.py"
        model.side_effect = [
            ({"action": "read_release_sources"}, usage()),
            ({"action": "finish"}, usage()),
            (finding("ticket") | {"target": source}, usage()),
        ]
        result = run_agent("DEMO-2", 11)
        inputs = [
            json.loads(call.args[0][1]["content"]) for call in model.call_args_list
        ]
        initial, second, report = inputs
        self.assertNotIn(source, initial["evidence"])
        self.assertIn("organizationLabel: str", second["evidence"][source])
        self.assertNotIn("read_release_sources", second["available_tools"])
        self.assertEqual(report, second["evidence"])
        self.assertIn(source, result["trace"][0]["returned"])
        self.assertIn(source, result["comment"])
        self.assertEqual(result["metrics"]["input_tokens"], 30)
        self.assertEqual(result["metrics"]["output_tokens"], 15)
        self.assertEqual(result["metrics"]["latency_ms"], 45)

    @patch("triage.ollama.generate")
    def test_cannot_cite_unread_evidence(self, model):
        """Проверяет отклонение ссылки на действия пользователя, которые Agent+Tools не запрашивал."""
        model.side_effect = [
            ({"action": "read_release_sources"}, usage()),
            ({"action": "finish"}, usage()),
            (finding("trail/never-read"), usage()),
        ]
        with self.assertRaisesRegex(OllamaError, "не получал"):
            run_agent("DEMO-2")

    @patch("triage.ollama.generate")
    def test_cannot_select_unread_file_as_fix_target(self, model):
        """Проверяет запрет на правку файла вне прочитанных исходников."""
        invalid = finding("ticket") | {"target": "source/unknown/backend.py"}
        model.side_effect = [
            ({"action": "read_release_sources"}, usage()),
            ({"action": "finish"}, usage()),
            (invalid, usage()),
        ]
        with self.assertRaisesRegex(OllamaError, "файле"):
            run_agent("DEMO-2")

    @patch("triage.ollama.generate")
    def test_unknown_or_repeated_action_stops_loop(self, model):
        """Проверяет остановку при неизвестной или повторной команде модели."""
        for actions in (["unknown"], ["read_breadcrumbs", "read_breadcrumbs"]):
            with self.subTest(actions=actions):
                model.side_effect = [({"action": name}, usage()) for name in actions]
                with self.assertRaisesRegex(OllamaError, "недоступное действие"):
                    run_agent("DEMO-2")

    @patch("triage.ollama.generate")
    def test_after_all_three_tools_the_fourth_call_is_the_report(self, model):
        """Проверяет завершение расследования после исчерпания трёх инструментов."""
        actions = ["compare_events", "read_breadcrumbs", "read_release_sources"]
        model.side_effect = [({"action": action}, usage()) for action in actions] + [
            (finding("ticket"), usage())
        ]
        result = run_agent("DEMO-1")
        self.assertEqual([s["action"] for s in result["trace"]], actions + ["report"])
        self.assertEqual(len(result["trace"][0]["returned"]), 2)
        self.assertEqual(
            result["trace"][1]["returned"], ["trail/" + result["event_id"]]
        )

    def test_sources_only_from_selected_release(self):
        """Проверяет, что исходник другого релиза не попадёт в разбор."""
        case = load_case("DEMO-2")
        context, _ = incident_input(case)
        case["sources"]["other-release"] = {"private.py": "foreign code"}
        snippets = read_tool("read_release_sources", case, context["event"])
        self.assertEqual(
            set(snippets),
            {
                "source/profile-0.8.2/profile_card.py",
                "source/profile-0.8.2/history-card.ts",
            },
        )
        self.assertEqual(
            read_tool("read_release_sources", case, {"release": "unknown"}), {}
        )

    @patch("triage.ollama.generate")
    def test_cli_writes_agent_draft_separately(self, model):
        """Проверяет сохранение черновика Agent+Tools в отдельном каталоге при ранней остановке."""
        model.side_effect = [
            ({"action": "finish"}, usage()),
            ({"artifact": "source"}, usage()),
        ]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "sys.argv", ["triage", "DEMO-2", "--agent"]
        ), patch(
            "triage.__main__.Path", side_effect=lambda p: Path(tmp) / p
        ), redirect_stdout(
            StringIO()
        ):
            main()
            output = Path(tmp) / ".runtime"
            draft = json.loads((output / "agent/DEMO-2.json").read_text())
            self.assertEqual(draft["mode"], "Agent+Tools")
            self.assertEqual(draft["trace"][0]["action"], "finish")
            self.assertFalse((output / "baseline").exists())

    @patch("triage.ollama.generate")
    def test_cli_requests_trace_for_external_timeout(self, model):
        """Проверяет, что при таймауте выбор модели превращается в запрос трассы вызова."""
        model.side_effect = [
            ({"action": "read_release_sources"}, usage()),
            ({"action": "finish"}, usage()),
            ({"probe": "trace"}, usage()),
        ]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "sys.argv", ["triage", "DEMO-9", "--agent"]
        ), patch(
            "triage.__main__.Path", side_effect=lambda p: Path(tmp) / p
        ), redirect_stdout(
            StringIO()
        ):
            main()
            result = json.loads((Path(tmp) / ".runtime/agent/DEMO-9.json").read_text())
        self.assertEqual(result["finding"]["confidence"], "insufficient")
        self.assertIn("трассу", result["finding"]["next_step"])
        self.assertEqual(result["metrics"]["input_tokens"], 30)
        self.assertTrue(
            any(ref.startswith("source/") for ref in result["finding"]["evidence"])
        )

    @patch("triage.ollama.generate")
    def test_requests_source_for_event_release(self, model):
        """Проверяет запрос исходника упавшей сборки при наличии только старого кода."""
        from triage import investigate

        model.side_effect = [
            ({"action": "read_release_sources"}, usage()),
            ({"action": "finish"}, usage()),
            ({"artifact": "source"}, usage()),
        ]
        result = investigate("DEMO-20")
        finding = result["finding"]
        context, _ = incident_input(load_case("DEMO-20"))
        self.assertIn(context["event"]["release"], finding["next_step"])
        self.assertEqual(finding["target"], "need_more_evidence")
        self.assertTrue(all(ref.startswith("event/") for ref in finding["evidence"]))

    @patch("triage.ollama.generate")
    def test_unknown_diagnostic_check_is_rejected(self, model):
        """Проверяет контролируемый отказ при некорректном выборе диагностики."""
        model.side_effect = [
            ({"action": "finish"}, usage()),
            ({"probe": "unknown"}, usage()),
        ]
        with self.assertRaisesRegex(
            OllamaError, "неизвестную диагностическую проверку"
        ):
            run_agent("DEMO-9")
