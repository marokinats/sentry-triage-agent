"""Чтение связанных данных Jira и Sentry из локальных примеров."""

from datetime import datetime
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

CASES = Path(__file__).resolve().parents[1] / "demo" / "cases"
ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,29}-[1-9][0-9]{0,11}")
ISSUE_PATH = re.compile(r"/(?:organizations/[^/]+/)?issues/([0-9]+)/?")


class FixtureError(ValueError):
    """Задачу Jira не удалось загрузить или связать с группой событий Sentry."""


def sentry_group(description: str, base_url: str) -> str:
    """Находит в описании Jira номер группы на указанном сервере Sentry."""
    base = urlsplit(base_url)
    for link in re.findall(r"https?://[^\s<>\[\]|]+", description):
        url = urlsplit(link.rstrip(".,;)"))
        if (url.scheme, url.netloc) == (base.scheme, base.netloc):
            match = ISSUE_PATH.fullmatch(url.path)
            if match:
                return match[1]
    raise FixtureError("В задаче нет ссылки на группу ошибок заданного Sentry.")


def load_case(key: str, directory: Path = CASES) -> dict:
    """Загружает задачу по ключу и проверяет принадлежность событий указанной группе."""
    if not ISSUE_KEY.fullmatch(key):
        raise FixtureError("Ожидается ключ задачи Jira, например DEMO-1.")
    path = directory / f"{key}.json"
    if not path.is_file():
        raise FixtureError(f"Задача {key} не найдена.")
    case = json.loads(path.read_text(encoding="utf-8"))
    if case["jira"]["key"] != key:
        raise FixtureError("Ключ Jira в файле расходится с запрошенным.")
    group = sentry_group(case["jira"]["fields"]["description"], case["sentry_url"])
    if any(str(event["groupID"]) != group for event in case["events"]):
        raise FixtureError("В примере есть событие из другой группы Sentry.")
    return case


def app_frame(event: dict) -> dict | None:
    """Находит ближайший к исключению кадр кода приложения, пропуская библиотечные вызовы."""
    for entry in event.get("entries", []):
        if entry.get("type") == "exception":
            for exc in reversed(entry.get("data", {}).get("values", [])):
                for frame in reversed((exc.get("stacktrace") or {}).get("frames", [])):
                    if frame.get("inApp"):
                        return frame
    return None


def incident_input(case: dict) -> tuple[dict, str]:
    """Выбирает последнее событие и готовит одинаковые исходные данные для Baseline и Agent+Tools."""
    if not case["events"]:
        raise FixtureError("В этой группе Sentry нет событий для разбора.")
    event = max(
        case["events"], key=lambda item: datetime.fromisoformat(item["dateCreated"])
    )
    frame = app_frame(event)
    release = event.get("release")
    event_context = {
        "id": event["eventID"],
        "time": event["dateCreated"],
        "error": event["title"],
        "release": release.get("version") if isinstance(release, dict) else release,
        "frame": (
            {k: frame.get(k) for k in ("filename", "function", "lineNo")}
            if frame
            else None
        ),
    }
    fields = case["jira"]["fields"]
    context = {
        "issue_key": case["jira"]["key"],
        "summary": fields["summary"],
        "description": fields.get("description", ""),
        "event": event_context,
    }
    event_url = (
        f'{case["sentry_url"]}/issues/{event["groupID"]}/events/{event["eventID"]}/'
    )
    return context, event_url
