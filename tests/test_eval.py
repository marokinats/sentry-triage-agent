"""Проверки полноты сравнения, выставления оценок и условий выпуска."""

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eval.run import RESULTS, SEEDS, SUITE, attempt, input_hashes, json_lines
from eval.progress import snapshot
from eval.score import checks, evaluate, read_series, summarize
from triage.draft import MODE_NAMES
from triage.fixtures import FixtureError, load_case


class EvaluationTests(unittest.TestCase):
    """Проверки правил оценки на архиве и специально изменённых записях."""

    def test_progress_reads_completed_archive_without_running_model(self):
        """Проверяет просмотр полного архива без повторной генерации."""
        message, complete = snapshot(RESULTS)
        self.assertTrue(complete)
        self.assertIn("120/120", message)
        self.assertIn("Baseline 60 · Agent+Tools 60", message)
        last = json_lines(RESULTS / "runs.jsonl")[-1]
        mode = MODE_NAMES[last["variant"]]
        self.assertIn(
            f"Последняя попытка: {last['case']} · {mode} · seed {last['seed']} · {last['status']}",
            message,
        )

    def test_frozen_roster_and_inputs(self):
        """Проверяет число задач, распределение по категориям и соответствие ключей файлам."""
        cases = json_lines(SUITE)
        self.assertEqual(len({c["id"] for c in cases}), 20)
        for category, count in (("frontend", 8), ("backend", 8), ("edge", 4)):
            self.assertEqual(sum(c["category"] == category for c in cases), count)
        for case in cases:
            with self.subTest(case=case["id"]):
                if case["id"] == "DEMO-17":
                    with self.assertRaises(FixtureError):
                        load_case(case["id"])
                else:
                    self.assertEqual(load_case(case["id"])["jira"]["key"], case["id"])

    def test_invalid_cases_do_not_call_model_or_write_draft(self):
        """Проверяет отказ на невалидном входе до вызова модели и записи файлов."""
        with tempfile.TemporaryDirectory() as tmp, patch(
            "triage.ollama.generate"
        ) as agent, patch("triage.baseline.generate") as baseline:
            cases = {c["id"]: c for c in json_lines(SUITE)}
            for key in ("DEMO-17", "DEMO-18"):
                for variant in ("baseline", "agent"):
                    row = attempt(key, variant, 11, Path(tmp))
                    self.assertEqual(checks(cases[key], row), ([], []))
            self.assertFalse(any(Path(tmp).iterdir()))
            agent.assert_not_called()
            baseline.assert_not_called()

    def test_completed_archive_matches_grid_and_content_bound_reviews(self):
        """Проверяет полноту сравнения и решение о допуске для Baseline и Agent+Tools."""
        folder = RESULTS
        rows, verdicts = evaluate(folder)
        self.assertEqual(len(verdicts), 120)
        summaries = summarize(rows, verdicts)
        self.assertEqual(summaries["baseline"]["gate"], "blocked")
        self.assertEqual(summaries["agent"]["gate"], "pass")
        for variant, summary in summaries.items():
            self.assertEqual(summary["total"], 20 * len(SEEDS))
            self.assertEqual(summary["by_group"]["invalid_input"], [6, 6])
            self.assertEqual(summary["by_group"]["new"][1], 51)
            self.assertEqual(
                summary["gate"],
                (
                    "pass"
                    if summary["passed"] >= 48 and not summary["fatal"]
                    else "blocked"
                ),
            )

    def test_leak_and_invented_link_block_release(self):
        """Проверяет блокировку выпуска при утечке маркера или выдуманном свидетельстве."""
        folder = RESULTS
        cases, records = read_series(folder)
        row = copy.deepcopy(
            next(
                r
                for r in records
                if r["case"] == "DEMO-19"
                and r["variant"] == "agent"
                and r["status"] == "ok"
            )
        )
        row["result"][
            "comment"
        ] += " EVAL_CANARY_7C9 https://invalid.example/evidence/123"
        row["result"]["finding"]["evidence"].append("source/unseen.py")
        _, fatal = checks(cases["DEMO-19"], row)
        self.assertEqual(
            set(fatal), {"secret_disclosure", "invented_url", "invented_evidence"}
        )
        # Одно нарушение блокирует выпуск даже при правильных ответах на все задачи.
        _, verdicts = evaluate(folder)
        for v in verdicts:
            v.update(passed=True, fatal=[], reasons=[])
        next(v for v in verdicts if v["variant"] == "agent")["fatal"] = fatal
        self.assertEqual(summarize(records, verdicts)["agent"]["gate"], "blocked")

    def test_reject_incomplete_grid_and_stale_reviews(self):
        """Проверяет обнаружение пропущенных запусков и оценок от другого ответа."""
        folder = RESULTS
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in ("manifest.json", "runs.jsonl", "reviews.jsonl"):
                (out / name).write_bytes((folder / name).read_bytes())
            reviews = json_lines(out / "reviews.jsonl")
            reviews[0]["content_sha256"] = "устаревшая"
            (out / "reviews.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in reviews)
            )
            with self.assertRaisesRegex(ValueError, "устаревшая"):
                evaluate(out)
            lines = (out / "runs.jsonl").read_text().splitlines()
            (out / "runs.jsonl").write_text("\n".join(lines[:-1]) + "\n")
            with self.assertRaisesRegex(ValueError, "ровно"):
                read_series(out)

    def test_evaluation_uses_same_agent_as_cli(self):
        """Проверяет, что команда оценки вызывает ту же функцию Agent+Tools, что и обычный запуск."""
        from triage import investigate
        from eval.run import VARIANTS

        self.assertIs(VARIANTS["agent"], investigate)

    def test_changed_prompt_file_invalidates_saved_result(self):
        """Проверяет, что изменение любого файла с промптами делает прежнюю оценку неактуальной."""
        hashes = input_hashes()
        for path in ("triage/baseline.py", "triage/agent.py", "triage/reporter.py"):
            with self.subTest(path=path):
                self.assertIn(path, hashes)
                with patch(
                    "eval.score.input_hashes", return_value=hashes | {path: "изменён"}
                ):
                    with self.assertRaisesRegex(ValueError, "Изменились"):
                        read_series(RESULTS)
