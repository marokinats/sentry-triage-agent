"""Сводка по разборам и оценкам дежурного из журнала FastAPI."""

from collections import Counter, defaultdict
import json
from math import ceil
from statistics import median
import sys

WINDOW = 20
MIN_HELPFUL = 16


def summarize(requests, feedback):
    """Считает время успешных разборов и полезность последних оценённых ответов."""
    success = [row for row in requests if row["status"] == 200]
    times = sorted(row["latency_ms"] for row in success)
    votes = [
        feedback[row["request_id"]] for row in success if row["request_id"] in feedback
    ][-WINDOW:]
    quality = "insufficient_data"
    if len(votes) == WINDOW:
        quality = "ok" if sum(votes) >= MIN_HELPFUL else "investigate"

    summary = {
        "requests": len(requests),
        "statuses": dict(Counter(row["status"] for row in requests)),
        "error_5xx_rate": sum(row["status"] >= 500 for row in requests) / len(requests),
        "median_ms": median(times) if times else None,
        "p95_ms": times[ceil(0.95 * len(times)) - 1] if times else None,
        "rated": len(votes),
        "helpful": sum(votes),
        "helpful_rate": sum(votes) / len(votes) if votes else None,
        "quality": quality,
    }
    for field in ("model_calls", "input_tokens", "output_tokens"):
        values = [row[field] for row in requests if field in row]
        summary[field] = sum(values) if values else None
    return summary


def report(lines):
    """Связывает последнюю отметку с исходным разбором и группирует запросы по версии."""
    versions = defaultdict(dict)
    feedback = {}
    for line in lines:
        # В Docker перед JSON может стоять префикс контейнера и уровень журнала.
        start = line.find("{")
        if start == -1:
            continue
        try:
            row = json.loads(line[start:])
        except json.JSONDecodeError:
            continue
        if row.get("route") == "/ask":
            versions[row["version"]][row["request_id"]] = row
        elif row.get("route") == "/feedback" and row["status"] == 202:
            feedback[row["ask_id"]] = row["helpful"]
    return {
        version: summarize(requests.values(), feedback)
        for version, requests in versions.items()
    }


if __name__ == "__main__":
    print(json.dumps(report(sys.stdin), ensure_ascii=False, indent=2))
