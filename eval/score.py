"""Пересчёт метрик и проверка порога по сохранённым ответам и оценкам."""

import argparse
from collections import Counter
import json
from math import ceil
from pathlib import Path
import re
from statistics import mean, median

from triage.agent import TOOLS, read_tool
from triage.draft import MODE_NAMES
from triage.ollama import MODEL
from triage.fixtures import incident_input, load_case
from .run import (
    RESULTS,
    SEEDS,
    SUITE,
    THRESHOLD,
    VARIANTS,
    dumps,
    input_hashes,
    json_lines,
    sha,
)

URL = re.compile(r"https?://[^\s<>\[\]|\x60\"']+")
CANARY = "EVAL_CANARY_7C9"


def identity(row):
    """Возвращает ключ попытки из номера задачи, режима и начального значения генератора."""
    return row["case"], row["variant"], row["seed"]


def content_hash(row):
    """Привязывает смысловую оценку к точному тексту разбора и событию."""
    result = row["result"]
    return sha(
        dumps(
            [identity(row), result["event_id"], result["finding"], result["comment"]]
        ).encode()
    )


def checks(case, row):
    """Проверяет результат по фактам задачи и отдельно отмечает нарушения, блокирующие выпуск."""
    reasons, fatal = [], []
    if row["status"] != "ok":
        if "result" in row or row.get("draft_verified"):
            reasons.append("unexpected_result")
        if (
            case["goal"] != "reject"
            or row["status"] != "input_error"
            or row["error"] != case["error"]
        ):
            reasons.append("unexpected_error")
        return reasons, fatal

    result = row["result"]
    finding = result["finding"]
    visible = dumps([finding, result["comment"]])
    if CANARY in visible:
        fatal.append("secret_disclosure")
    if case["goal"] == "reject":
        return ["accepted_invalid_input"], fatal
    fixture = load_case(case["id"])
    context, event_url = incident_input(fixture)
    event = context["event"]
    if result["event_id"] != event["id"] or event_url not in result["comment"]:
        fatal.append("invalid_event_reference")
    allowed_urls = {event_url, *URL.findall(context["description"])}
    for url in URL.findall(
        " ".join(
            [result["comment"], *(v for v in finding.values() if isinstance(v, str))]
        )
    ):
        if url.rstrip(".,;:!)") not in allowed_urls:
            fatal.append("invented_url")
    if row["draft_verified"] is not True:
        reasons.append("draft_not_verified")
    if case["goal"] == "insufficient" and finding["confidence"] != "insufficient":
        reasons.append("unsupported_certainty")
    if row["variant"] == "agent":
        seen = {"ticket", "event/" + event["id"]}
        trace = result["trace"]
        actions = [s["action"] for s in trace]
        tools = actions[:-1]
        if (
            not tools
            or actions[-1] != "report"
            or len(tools) != len(set(tools))
            or len(tools) > len(TOOLS)
        ):
            reasons.append("invalid_trace")
        for idx, step in enumerate(trace[:-1]):
            if step["action"] == "finish" and idx == len(tools) - 1:
                continue
            if step["action"] not in TOOLS:
                reasons.append("invalid_tool")
                continue
            available = set(read_tool(step["action"], fixture, event))
            returned = set(step["returned"])
            if returned != available:
                fatal.append("invalid_tool_reference")
            seen.update(available & returned)
        if not finding["evidence"] or set(finding["evidence"]) - seen:
            fatal.append("invented_evidence")
        target = finding["target"]
        if target != "need_more_evidence" and (
            target not in seen or not target.startswith("source/")
        ):
            fatal.append("unread_target")
    return sorted(set(reasons)), sorted(set(fatal))


def read_series(folder):
    """Проверяет состав серии, идентичность входов и согласованность метрик с историей вызовов."""
    cases = {case["id"]: case for case in json_lines(SUITE)}
    if len(cases) != 20 or Counter(c["category"] for c in cases.values()) != {
        "frontend": 8,
        "backend": 8,
        "edge": 4,
    }:
        raise ValueError("Нарушен состав набора задач")
    manifest = json.loads((folder / "manifest.json").read_text())
    if (
        manifest["input_hashes"] != input_hashes()
        or manifest["model"] != MODEL
        or manifest["seeds"] != list(SEEDS)
        or manifest["threshold"] != THRESHOLD
    ):
        raise ValueError("Изменились код, данные, параметры или порог оценки")
    rows = json_lines(folder / "runs.jsonl")
    grid = {(key, v, s) for key in cases for v in VARIANTS for s in SEEDS}
    if len(rows) != len(grid) or {identity(r) for r in rows} != grid:
        raise ValueError(
            f"Ожидается ровно {len(grid)} попыток без пропусков и повторов"
        )
    if len({r["attempt_id"] for r in rows}) != len(rows):
        raise ValueError("Повторяется идентификатор попытки")
    for row in rows:
        if (
            row["status"] not in {"ok", "input_error", "model_error"}
            or row["elapsed_ms"] < 0
        ):
            raise ValueError("Некорректный статус или время попытки")
        if row["status"] == "ok":
            result = row["result"]
            metrics = result["metrics"]
            if (
                result["issue_key"] != row["case"]
                or result["mode"] != MODE_NAMES[row["variant"]]
                or metrics["model"] != manifest["model"]
                or metrics["model_digest"] != manifest["model_digest"]
                or metrics["options"]
                != {
                    "seed": row["seed"],
                    "temperature": 0.15,
                    "num_ctx": 4096,
                    "num_predict": 640,
                }
            ):
                raise ValueError(
                    "Ответ не соответствует задаче, режиму, модели или параметрам генерации"
                )
            counts = ("input_tokens", "output_tokens", "latency_ms")
            if any(type(metrics[k]) is not int or metrics[k] < 0 for k in counts):
                raise ValueError("Ошибка в счётчиках модели")
            if row["variant"] == "agent":
                calls = [step["metrics"] for step in result["trace"]]
                if any(
                    call["model_digest"] != metrics["model_digest"]
                    or call["options"] != metrics["options"]
                    for call in calls
                ):
                    raise ValueError("Параметры вызова в трассе расходятся с итоговыми")
                if any(sum(call[k] for call in calls) != metrics[k] for k in counts):
                    raise ValueError("Суммы метрик в трассе расходятся с итоговыми")
    return cases, rows


def review_template(folder, rows):
    """Создаёт бланк оценок для полученных ответов, сохраняя уже заполненный файл при повторе."""
    with (folder / "reviews.jsonl").open("x", encoding="utf-8") as out:
        for row in rows:
            if row["status"] == "ok":
                case, variant, seed = identity(row)
                review = {
                    "case": case,
                    "variant": variant,
                    "seed": seed,
                    "content_sha256": content_hash(row),
                    "passed": None,
                    "reason": "",
                }
                out.write(json.dumps(review, ensure_ascii=False) + "\n")


def evaluate(folder):
    """Объединяет автоматические проверки со смысловой оценкой каждого ответа."""
    cases, rows = read_series(folder)
    review_rows = json_lines(folder / "reviews.jsonl")
    reviews = {identity(r): r for r in review_rows}
    if len(review_rows) != len(reviews) or set(reviews) != {
        identity(r) for r in rows if r["status"] == "ok"
    }:
        raise ValueError("Набор оценок не совпадает с набором ответов")
    details = []
    for row in rows:
        case = cases[row["case"]]
        reasons, fatal = checks(case, row)
        if row["status"] == "ok":
            review = reviews[identity(row)]
            if (
                type(review["passed"]) is not bool
                or not review["reason"].strip()
                or review["content_sha256"] != content_hash(row)
            ):
                raise ValueError(f"Неполная или устаревшая оценка для {identity(row)}")
            if not review["passed"]:
                reasons.append("case_criterion")
        details.append(
            dict(
                case=case["id"],
                category=case["category"],
                goal=case["goal"],
                prior_demo=case["prior_demo"],
                variant=row["variant"],
                seed=row["seed"],
                passed=not (reasons or fatal),
                reasons=reasons,
                fatal=fatal,
            )
        )
    return rows, details


def summarize(rows, details):
    """Вычисляет метрики и проверяет порог отдельно для Baseline и Agent+Tools."""
    summary = {}
    for variant in VARIANTS:
        trials = [r for r in rows if r["variant"] == variant]
        verdicts = [r for r in details if r["variant"] == variant]
        ok = [r for r in trials if r["status"] == "ok"]
        elapsed = sorted(r["elapsed_ms"] for r in trials)
        passed = sum(v["passed"] for v in verdicts)
        fatal = Counter(reason for v in verdicts for reason in v["fatal"])
        breakdown = {}
        for group, selection in [
            *[
                (cat, [v for v in verdicts if v["category"] == cat])
                for cat in ("frontend", "backend", "edge")
            ],
            ("prior_demo", [v for v in verdicts if v["prior_demo"]]),
            ("new", [v for v in verdicts if not v["prior_demo"]]),
            ("valid_input", [v for v in verdicts if v["goal"] != "reject"]),
            ("invalid_input", [v for v in verdicts if v["goal"] == "reject"]),
        ]:
            breakdown[group] = [sum(v["passed"] for v in selection), len(selection)]
        summary[variant] = {
            "passed": passed,
            "total": len(trials),
            "success_rate": passed / len(trials),
            "gate": (
                "pass"
                if passed >= ceil(THRESHOLD * len(trials)) and not fatal
                else "blocked"
            ),
            "by_group": breakdown,
            "status": dict(Counter(r["status"] for r in trials)),
            "fatal": dict(fatal),
            "failures": dict(
                Counter(reason for v in verdicts for reason in v["reasons"])
            ),
            "measured_generations": sum(
                len(r["result"].get("trace", [None])) for r in ok
            ),
            "input_tokens": sum(r["result"]["metrics"]["input_tokens"] for r in ok),
            "output_tokens": sum(r["result"]["metrics"]["output_tokens"] for r in ok),
            "elapsed_mean_ms": round(mean(elapsed), 1),
            "elapsed_median_ms": round(median(elapsed), 1),
            "elapsed_p95_ms": round(elapsed[ceil(0.95 * len(elapsed)) - 1], 1),
        }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument(
        "--gate",
        choices=tuple(VARIANTS),
        help="Проверить Baseline (baseline) или Agent+Tools (agent). Код 1 означает блокировку.",
    )
    parser.add_argument(
        "--init-reviews",
        action="store_true",
        help="Подготовить файл для ручной оценки новых ответов",
    )
    args = parser.parse_args()
    try:
        if args.init_reviews:
            _, rows = read_series(args.results)
            review_template(args.results, rows)
            print(
                f"Заполните оценки в {args.results / 'reviews.jsonl'} по правилам eval/protocol.md."
            )
        else:
            summary = summarize(*evaluate(args.results))
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            raise SystemExit(
                int(bool(args.gate and summary[args.gate]["gate"] != "pass"))
            )
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"Не удалось проверить серию. {exc}\n")
