"""Сравнение Baseline и Agent+Tools на одном наборе задач с возможностью продолжить после остановки."""

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import platform
import subprocess
from time import monotonic
from uuid import uuid4

from triage import investigate
from triage.baseline import run_baseline
from triage.draft import save_draft, write_atomic
from triage.fixtures import FixtureError
from triage.ollama import MODEL, OllamaError, OllamaUnavailable, _request

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "eval/cases.jsonl"
SEEDS = (11, 22, 33)
VARIANTS = {"baseline": run_baseline, "agent": investigate}
THRESHOLD = 0.8
RESULTS = ROOT / "artifacts/eval"
DEFAULT_OUT = ROOT / ".runtime/eval"


def json_lines(path):
    """Читает записи JSONL по одной на строку, пропуская пустые строки."""
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def sha(value):
    """Вычисляет SHA-256, чтобы обнаружить изменение входных данных или ответа."""
    return hashlib.sha256(value).hexdigest()


def dumps(obj):
    """Сериализует JSON с постоянным порядком полей для сравнения и вычисления хешей."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def input_hashes():
    """Фиксирует код, правила оценки и данные задач для проверки воспроизводимости."""
    files = [
        *sorted((ROOT / "triage").glob("*.py")),
        SUITE,
        ROOT / "eval/protocol.md",
        Path(__file__).resolve(),
        ROOT / "eval/score.py",
    ]
    files.extend(
        ROOT / "demo/cases" / (case["id"] + ".json") for case in json_lines(SUITE)
    )
    return {str(file.relative_to(ROOT)): sha(file.read_bytes()) for file in files}


def manifest():
    """Фиксирует окружение, модель, коммит Git и хеши файлов перед началом сравнения."""
    model = next(
        (m for m in _request("/api/tags")["models"] if m["name"] == MODEL), None
    )
    if not model or not model.get("digest"):
        raise OllamaError(f"Для прогона требуется локальная модель {MODEL}.")
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "git_head": commit,
        "input_hashes": input_hashes(),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "model": MODEL,
        "model_digest": model["digest"],
        "ollama": _request("/api/version")["version"],
        "seeds": list(SEEDS),
        "threshold": THRESHOLD,
    }


def attempt(case_id, variant, seed, draft_dir):
    """Выполняет одну попытку, проверяет запись черновика и измеряет полное время разбора."""
    started = monotonic()
    row = {
        "case": case_id,
        "variant": variant,
        "seed": seed,
        "attempt_id": str(uuid4()),
    }
    try:
        result = VARIANTS[variant](case_id, seed)
    except FixtureError as exc:
        row.update(status="input_error", error=str(exc))
    except OllamaUnavailable:
        # При сбое сервера оставляем попытку незавершённой для повтора.
        raise
    except OllamaError as exc:
        row.update(status="model_error", error=str(exc))
    else:
        path = save_draft(result, draft_dir / variant / str(seed))
        row.update(
            status="ok",
            draft_verified=json.loads(path.read_bytes()) == result,
            result=result,
        )
    row["elapsed_ms"] = round((monotonic() - started) * 1000, 2)
    return row


def run(out):
    """Запускает Baseline и Agent+Tools на всех задачах или продолжает прерванную серию."""
    if (out / "runs.jsonl").exists():
        raise ValueError("Это архив готовой серии. Выберите новую папку для прогона.")
    current = manifest()
    path = out / "manifest.json"
    if path.exists():
        original = json.loads(path.read_text())
        for key in current.keys() - {"created_at", "git_head"}:
            if original.get(key) != current[key]:
                raise ValueError(
                    f"Изменился {key}. Выберите новую папку для нового прогона."
                )
    else:
        write_atomic(path, json.dumps(current, ensure_ascii=False, indent=2) + "\n")
    checkpoint = out / ".checkpoint"
    rows = []
    for n, case in enumerate(json_lines(SUITE)):
        for index, seed in enumerate(SEEDS):
            # Чередуем Baseline и Agent+Tools, чтобы время запуска модели распределялось равномернее.
            order = list(VARIANTS) if (n + index) % 2 == 0 else list(reversed(VARIANTS))
            for variant in order:
                stamp = checkpoint / f"{case['id']}-{variant}-{seed}.json"
                if stamp.exists():
                    row = json.loads(stamp.read_text())
                else:
                    row = attempt(case["id"], variant, seed, out / ".drafts")
                    if (
                        row["status"] == "ok"
                        and row["result"]["metrics"]["model_digest"]
                        != current["model_digest"]
                    ):
                        raise ValueError("Во время eval изменилась версия модели.")
                    write_atomic(stamp, dumps(row) + "\n")
                rows.append(row)
        print(f"{case['id']}: {len(rows)} попыток", flush=True)
    write_atomic(out / "runs.jsonl", "".join(dumps(row) + "\n" for row in rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT,
        help="Каталог для результатов новой серии",
    )
    args = parser.parse_args()
    if (args.out / "runs.jsonl").exists():
        parser.exit(
            0,
            "Серия уже завершена. Для нового запуска задайте другую папку через --out.\n",
        )
    try:
        args.out.mkdir(parents=True, exist_ok=True)
        with (args.out / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args.out)
    except BlockingIOError:
        parser.exit(
            1,
            "В этом каталоге уже идёт оценка. Для наблюдения используйте python -m eval.progress.\n",
        )
    except (OllamaError, ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
