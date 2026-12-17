"""Запись сравнения Baseline и Agent+Tools в локальный MLflow."""

import argparse
import json
from pathlib import Path
import subprocess

import mlflow
from mlflow.tracing.destination import MlflowExperiment

from triage.draft import MODE_NAMES
from .run import RESULTS, ROOT, dumps, sha
from .score import evaluate, summarize

STORE = ROOT / ".runtime/mlruns"
EXPERIMENT = "sentry-triage"
MODEL_NAME = "sentry-triage-agent"


def register_agent(run_id: str) -> int:
    """Сохраняет код Agent+Tools и примеры задач в реестре без весов Qwen."""

    @mlflow.pyfunc.utils.pyfunc
    def predict(model_input: list[str]) -> list[str]:
        """Принимает ключи Jira и возвращает комментарии агента через локальную Ollama."""
        from triage import investigate

        return [investigate(key)["comment"] for key in model_input]

    mlflow.pyfunc.log_model(
        artifact_path="agent",
        python_model=predict,
        code_paths=[str(ROOT / "triage"), str(ROOT / "demo")],
        pip_requirements=[f"mlflow=={mlflow.__version__}"],
    )
    version = mlflow.register_model(f"runs:/{run_id}/agent", MODEL_NAME)
    return int(version.version)


def track(folder: Path, store: Path = STORE) -> dict:
    """Пересчитывает оценки по архиву и записывает отдельный запуск для каждого режима."""
    rows, details = evaluate(folder)
    scores = summarize(rows, details)
    manifest = json.loads((folder / "manifest.json").read_text())
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    params = {
        k: manifest[k]
        for k in ("model", "model_digest", "python", "ollama", "seeds", "threshold")
    }
    options = next(
        (row["result"]["metrics"]["options"] for row in rows if row["status"] == "ok"),
        {},
    )
    params.update({k: v for k, v in options.items() if k != "seed"})
    tags = {
        "source": "saved_eval",
        "git_commit": commit,
        "eval_sha256": manifest["input_hashes"]["eval/cases.jsonl"],
        "inputs_sha256": sha(dumps(manifest["input_hashes"]).encode()),
    }
    mlflow.set_tracking_uri(store.resolve().as_uri())
    mlflow.set_registry_uri(mlflow.get_tracking_uri())
    experiment = mlflow.set_experiment(EXPERIMENT)
    mlflow.tracing.set_destination(
        MlflowExperiment(experiment_id=experiment.experiment_id)
    )
    runs = {}
    for variant, score in scores.items():
        name = MODE_NAMES[variant]
        attempts = [row for row in rows if row["variant"] == variant]
        verdicts = [item for item in details if item["variant"] == variant]
        with mlflow.start_run(
            run_name=name, tags={**tags, "gate": score["gate"]}
        ) as run:
            mlflow.log_params(params)
            mlflow.log_metrics(
                {k: v for k, v in score.items() if isinstance(v, (int, float))}
            )
            mlflow.log_artifact(__file__)
            mlflow.log_artifact(str(folder / "manifest.json"))
            mlflow.log_dict(score, "summary.json")
            mlflow.log_dict(
                {"attempts": attempts, "verdicts": verdicts}, "evaluation.json"
            )
            runs[name] = {
                "run_id": run.info.run_id,
                "passed": score["passed"],
                "total": score["total"],
                "gate": score["gate"],
            }
            if variant == "agent" and score["gate"] == "pass":
                runs[name]["model_version"] = register_agent(run.info.run_id)
    return runs


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--results",
        type=Path,
        default=RESULTS,
        help="Каталог с ответами и проверенными оценками",
    )
    args = parser.parse_args()
    runs = track(args.results)
    print(json.dumps(runs, ensure_ascii=False, indent=2))
    if runs[MODE_NAMES["agent"]]["gate"] != "pass":
        raise SystemExit(1)
