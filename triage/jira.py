"""Загрузка задачи и событий для общего цикла Agent+Tools."""

from functools import partial
import os
from pathlib import Path
import tomllib

from . import forgejo, ollama, sentry
from .fixtures import ISSUE_KEY, FixtureError
from .sources import clean, request

RUNTIME = Path(__file__).resolve().parents[1] / ".runtime"


def read_issue(key, config, token):
    """Запрашивает у Jira заголовок, описание и дату создания задачи через REST API."""
    issue = request(
        f"{config['jira'].rstrip('/')}/rest/api/2/issue/{key}",
        token=token,
        params={"fields": "summary,description,created"},
    )
    if not isinstance(issue, dict) or issue.get("key") != key:
        raise ValueError("Jira не вернула запрошенную задачу.")
    return issue["fields"]


def load_case(key: str):
    """Возвращает данные для агента и функцию чтения кода по запросу модели."""
    if not ISSUE_KEY.fullmatch(key):
        raise FixtureError("Ожидается ключ Jira вида PROJECT-123.")
    token = os.getenv("JIRA_TOKEN", "").strip()
    if not token:
        raise ValueError(
            "Задайте переменную окружения JIRA_TOKEN с личным токеном Jira."
        )
    path = RUNTIME / "jira.toml"
    if not path.is_file():
        raise ValueError("Заполните .runtime/jira.toml по примеру из README.")
    config = tomllib.loads(path.read_text())
    ollama.check_local_model()
    fields = read_issue(key, config, token)
    events = sentry.load_events(fields, config)
    first = events[0]
    base = f"{config['sentry'].rstrip('/')}/organizations/{config['organization']}"
    case = {
        "jira": {
            "key": key,
            "url": f"{config['jira'].rstrip('/')}/browse/{key}",
            "fields": {
                "summary": clean(fields["summary"]),
                "description": f"{base}/issues/{first['groupID']}/\nОперация {first['transaction']}",
            },
        },
        "events": events,
        "sentry_url": base,
    }
    # Полный текст задачи нужен для поиска по стеку. В запрос модели он не входит.
    return case, partial(forgejo.snippets, first, fields, config)
