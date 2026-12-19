"""Цикл расследования Agent+Tools и инструменты для чтения данных Jira и Sentry."""

from datetime import datetime, timezone
from uuid import uuid4

from .draft import MODE_NAMES, render
from .fixtures import incident_input, load_case
from .ollama import OllamaError, ask
from .reporter import TRUST, report

TOOLS = {
    "read_release_sources": "Прочитать приложенные фрагменты кода версии, в которой произошло событие.",
    "read_breadcrumbs": "Прочитать последовательность действий перед выбранным событием.",
    "compare_events": "Сравнить ошибки, время и версии последних событий той же группы.",
}
PLAN = TRUST + """
Реши, какой доступный инструмент даст недостающее свидетельство для расследования.
Чтобы рекомендовать изменение в коде, сначала проверь код нужного релиза.
Если свидетельств достаточно или оставшиеся проверки бесполезны, выбери finish."""


def read_tool(name: str, case: dict, event: dict) -> dict:
    """Возвращает запрошенные моделью сведения в пределах одной группы ошибок и релиза события."""
    if name == "read_release_sources":
        release = event["release"]
        files = case.get("sources", {}).get(release, {})
        return {
            f"source/{release}/{path}": code
            for path, code in files.items()
            if code.strip()
        }
    if name == "read_breadcrumbs":
        selected = next(row for row in case["events"] if row["eventID"] == event["id"])
        messages = [
            row["message"]
            for entry in selected.get("entries", [])
            if entry.get("type") == "breadcrumbs"
            for row in entry["data"].get("values", [])
            if row.get("message")
        ]
        return {f"trail/{event['id']}": messages[-10:]} if messages else {}
    if name == "compare_events":
        rows = sorted(
            case["events"],
            key=lambda row: datetime.fromisoformat(row["dateCreated"]),
            reverse=True,
        )
        return {
            f"summary/{row['eventID']}": {
                k: row.get(k) for k in ("title", "dateCreated", "release")
            }
            for row in rows[:3]
        }
    raise OllamaError("Модель запросила неизвестный инструмент.")


def initial_evidence(context: dict) -> dict:
    """Готовит исходный контекст для первого шага, пока модель видит только задачу и последнее событие."""
    event = context["event"]
    return {
        "ticket": {k: context[k] for k in ("issue_key", "summary", "description")},
        f"event/{event['id']}": event,
    }


def run_agent(issue_key: str, seed: int = 11, *, source: str = "local") -> dict:
    """Запускает Agent+Tools и возвращает комментарий, историю действий и суммарные метрики."""
    fetch_sources = None
    if source == "local":
        case = load_case(issue_key)
    elif source == "jira":
        from . import jira

        case, fetch_sources = jira.load_case(issue_key)
    else:
        raise ValueError("Источник должен быть local или jira.")

    commit_url = None
    context, event_url = incident_input(case)
    evidence = initial_evidence(context)
    remaining = TOOLS.copy()
    trace = []
    while remaining:
        choices = [*remaining, "finish"]
        schema = {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": choices}},
            "required": ["action"],
            "additionalProperties": False,
        }
        decision, usage = ask(
            PLAN, {"available_tools": remaining, "evidence": evidence}, schema, seed
        )
        action = decision.get("action") if isinstance(decision, dict) else None
        if action not in choices:
            raise OllamaError("Модель выбрала недоступное действие.")
        step = {"action": action, "metrics": usage}
        trace.append(step)
        if action == "finish":
            break
        del remaining[action]
        if action == "read_release_sources" and fetch_sources is not None:
            files, commit_url = fetch_sources()
            case["sources"] = {context["event"]["release"]: files}
        observed = read_tool(action, case, context["event"])
        evidence.update(observed)
        step["returned"] = list(observed)

    finding, usage = report(evidence, seed)
    trace.append({"action": "report", "metrics": usage})
    if any(step["metrics"]["model_digest"] != usage["model_digest"] for step in trace):
        raise OllamaError("Версия модели изменилась во время расследования.")
    metrics = dict(usage)
    for key in ("input_tokens", "output_tokens", "latency_ms"):
        metrics[key] = sum(step["metrics"][key] for step in trace)
    target = (
        finding["target"]
        if finding["target"] != "need_more_evidence"
        else "уточняется после сбора свидетельств"
    )
    if commit_url and target.startswith("source/"):
        filename = target.split("/", 2)[2]
        target = f"[{filename}]({commit_url}/{filename})"
    comment = "\n".join(
        [
            render(finding, event_url),
            "Место правки — " + target,
            "Проверка исправления — " + finding["regression_test"],
            "Свидетельства — " + ", ".join(finding["evidence"]),
        ]
    )
    if source == "jira":
        comment = f"# [{issue_key}]({case['jira']['url']})\n\n" + comment.replace(
            "\n", "\n\n"
        )
    return {
        "issue_key": issue_key,
        "run_id": str(uuid4()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "mode": MODE_NAMES["agent"],
        "event_id": context["event"]["id"],
        "finding": finding,
        "comment": comment,
        "metrics": metrics,
        "trace": trace,
    }
