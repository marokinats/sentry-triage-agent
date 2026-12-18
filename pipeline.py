"""Проверка качества по сохранённым ответам и сборка локального выпуска."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

from eval import score
from eval.run import RESULTS, ROOT, THRESHOLD, VARIANTS, dumps, input_hashes, sha

OUTPUT = ROOT / ".runtime/pipeline"


def prepare(variant: str) -> dict:
    """Фиксирует режим, модель и хеши входов до подсчёта метрик."""
    if variant not in VARIANTS:
        raise ValueError("Неизвестный режим разбора")
    manifest = json.loads((RESULTS / "manifest.json").read_text())
    if manifest["input_hashes"] != input_hashes():
        raise ValueError("Изменились код или данные оценки")
    hashes = {
        name: sha((RESULTS / name).read_bytes())
        for name in ("manifest.json", "runs.jsonl", "reviews.jsonl")
    }
    return {
        "variant": variant,
        "model": manifest["model"],
        "model_digest": manifest["model_digest"],
        "eval_sha256": manifest["input_hashes"]["eval/cases.jsonl"],
        "archive_sha256": sha(dumps(hashes).encode()),
        "api_sha256": sha((ROOT / "api.py").read_bytes()),
        "requirements_sha256": sha((ROOT / "requirements.txt").read_bytes()),
    }


def evaluate(inputs: dict) -> dict:
    """Пересчитывает метрики выбранного режима тем же способом, что и eval.score."""
    scores = score.summarize(*score.evaluate(RESULTS))
    metrics = scores[inputs["variant"]]
    return {
        "inputs": inputs,
        "threshold": THRESHOLD,
        **{k: metrics[k] for k in ("passed", "total", "success_rate", "fatal", "gate")},
    }


def validate(report: dict) -> dict:
    """Останавливает выпуск при провале порога или критическом нарушении."""
    if report["gate"] != "pass":
        raise ValueError(
            f'Выпуск заблокирован: {report["passed"]}/{report["total"]}, '
            f'порог {THRESHOLD:.0%}, критических нарушений {sum(report["fatal"].values())}'
        )
    return report


def publish(approved: dict) -> dict:
    """Собирает архив FastAPI и повторно использует идентичный выпуск."""
    inputs = approved["inputs"]
    if approved["gate"] != "pass" or inputs["variant"] != "agent":
        raise ValueError("Для выпуска требуется прошедший проверку Agent+Tools")
    files = ["api.py", "requirements.txt"]
    files.extend(
        name for name in input_hashes() if name.startswith(("triage/", "demo/cases/"))
    )
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=OUTPUT) as folder:
        tmp = Path(folder) / "agent.zip"
        with ZipFile(tmp, "w") as archive:
            # ZipInfo задаёт одинаковую дату файлов при каждой сборке.
            for name in sorted(files):
                archive.writestr(ZipInfo(name), (ROOT / name).read_bytes())
            archive.writestr(ZipInfo("release.json"), dumps(approved))
        if prepare("agent") != inputs:
            raise ValueError("Входы изменились после оценки")
        digest = sha(tmp.read_bytes())
        path = OUTPUT / f"agent-{digest}.zip"
        reused = path.exists()
        if reused and sha(path.read_bytes()) != digest:
            raise ValueError("Хеш сохранённого выпуска не совпадает с именем файла")
        if not reused:
            tmp.replace(path)
    return {"file": path.name, "reused": reused}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=VARIANTS, default="agent")
    args = parser.parse_args()
    report = evaluate(prepare(args.variant))
    print(dumps(report))
    try:
        print(dumps(publish(validate(report))))
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
