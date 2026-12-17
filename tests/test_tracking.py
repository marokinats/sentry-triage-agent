"""Проверки локального MLflow без вызовов Qwen."""

import json
from importlib.util import find_spec
from pathlib import Path
import shutil
import tempfile
import unittest

from eval.run import RESULTS, json_lines


@unittest.skipUnless(
    find_spec("mlflow"), "Нужны зависимости из requirements-mlflow.txt"
)
class TrackingTests(unittest.TestCase):
    """Проверяет связь модели с запуском и блокировку при снижении качества."""

    def test_registry_respects_gate(self):
        """Проверяет, что при падении качества в реестре остаётся только первая версия."""
        import mlflow
        from eval.track import MODEL_NAME, track

        self.addCleanup(mlflow.tracing.reset)
        self.addCleanup(mlflow.set_tracking_uri, mlflow.get_tracking_uri())
        self.addCleanup(mlflow.set_registry_uri, mlflow.get_registry_uri())
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "mlruns"
            runs = track(RESULTS, store)
            client = mlflow.MlflowClient()
            baseline = client.get_run(runs["Baseline"]["run_id"])
            agent = client.get_run(runs["Agent+Tools"]["run_id"])
            self.assertEqual(baseline.data.tags["gate"], "blocked")
            self.assertEqual(agent.data.tags["gate"], "pass")
            self.assertEqual(agent.data.metrics["total"], 60)
            version = client.get_model_version(
                MODEL_NAME, runs["Agent+Tools"]["model_version"]
            )
            self.assertEqual(version.run_id, agent.info.run_id)

            # Меняем только оценки в копии архива. Ответы и исходный архив сохраняются.
            folder = shutil.copytree(RESULTS, Path(tmp) / "eval")
            reviews = folder / "reviews.jsonl"
            rows = json_lines(reviews)
            for row in rows:
                if row["variant"] == "agent":
                    row.update(passed=False, reason="Проверка блокировки выпуска.")
            reviews.write_text("".join(json.dumps(row) + "\n" for row in rows))
            blocked = track(folder, store)
            self.assertEqual(blocked["Agent+Tools"]["gate"], "blocked")
            self.assertEqual(len(client.search_model_versions()), 1)
