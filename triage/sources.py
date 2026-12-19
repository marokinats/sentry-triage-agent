"""Общие операции чтения для Jira, Sentry и Forgejo."""

import os
import re
import subprocess
from urllib.parse import urlsplit

import httpx


def request(url, *, token, params=None):
    """Читает JSON по HTTPS, не пересылая токен при перенаправлении."""
    if urlsplit(url).scheme != "https":
        raise ValueError("Для рабочих сервисов требуется HTTPS.")
    try:
        response = httpx.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            trust_env=False,
            follow_redirects=False,
            timeout=25,
        )
    except httpx.HTTPError as exc:
        raise ValueError(
            f"Нет ответа от {urlsplit(url).hostname}. Проверьте подключение."
        ) from exc
    if response.status_code != 200:
        raise ValueError(
            f"{urlsplit(url).hostname} вернул HTTP {response.status_code}. Проверьте доступ."
        )
    return response.json()


def run_command(args, **options):
    """Запускает утилиту без передачи токенов Jira и Sentry дочернему процессу."""
    env = os.environ.copy()
    env.pop("JIRA_TOKEN", None)
    env.pop("SENTRY_AUTH_TOKEN", None)
    return subprocess.run(args, env=env, capture_output=True, **options)


def clean(text):
    """Сокращает сообщения и скрывает распространённые секреты и личные данные."""
    value = " ".join((text or "").split())
    value = re.split(
        r"""(?i)\b(?:input|input_value|authorization|secret|bearer|token|cookie|password)\b['"]?\s*[:= ]""",
        value,
    )[0]
    return re.sub(r"https?://\S+|\S+@\S+\.\S+|\b\d{6,}\b|[\w-]{40,}", "…", value)[:250]
