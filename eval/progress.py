"""Просмотр прогресса Baseline и Agent+Tools без обращения к модели."""

import argparse
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import time

from triage.draft import MODE_NAMES
from .run import DEFAULT_OUT, SEEDS, SUITE, VARIANTS, json_lines


def snapshot(folder):
    """Считает завершённые попытки и показывает последнюю из них для наблюдения за прогоном."""
    total = len(json_lines(SUITE)) * len(SEEDS) * len(VARIANTS)
    archive = folder / "runs.jsonl"
    if archive.is_file():
        rows = json_lines(archive)
    else:
        files = sorted(
            (folder / ".checkpoint").glob("DEMO-*.json"),
            key=lambda f: f.stat().st_mtime_ns,
        )
        rows = [json.loads(f.read_bytes()) for f in files]
    counts = Counter(row["variant"] for row in rows)
    progress = " · ".join(f"{name} {counts[key]}" for key, name in MODE_NAMES.items())
    lines = [f"{datetime.now():%H:%M:%S}   Готово {len(rows)}/{total}   {progress}"]
    if rows:
        last = rows[-1]
        lines.append(
            f"Последняя попытка: {last['case']} · {MODE_NAMES[last['variant']]} · seed {last['seed']} · {last['status']}"
        )
        if last["status"] == "ok":
            result = last["result"]
            actions = " → ".join(step["action"] for step in result.get("trace", []))
            if actions:
                lines.append("Действия: " + actions)
            lines.append("Предложение: " + result["finding"]["next_step"])
        else:
            lines.append(last["error"])
    return "\n".join(lines), len(rows) == total


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Обновление каждые пять секунд до конца серии",
    )
    args = parser.parse_args()
    if not (args.out / "manifest.json").is_file():
        parser.exit(1, f"В {args.out} пока нет серии eval.\n")
    try:
        while True:
            message, complete = snapshot(args.out)
            print(message, flush=True)
            if complete or not args.watch:
                break
            time.sleep(5)
    except KeyboardInterrupt:
        pass
