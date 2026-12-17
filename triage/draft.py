"""Проверка структуры ответа и сохранение комментария по ключу Jira."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .ollama import OllamaError

MODE_NAMES = {"baseline": "Baseline", "agent": "Agent+Tools"}
TEXT_FIELDS = ("observation", "hypothesis", "next_step")
SCHEMA = {
    "type": "object",
    "properties": {
        **{field: {"type": "string", "minLength": 1} for field in TEXT_FIELDS},
        "confidence": {"type": "string", "enum": ["supported", "insufficient"]},
    },
    "required": [*TEXT_FIELDS, "confidence"],
    "additionalProperties": False,
}


def validate(finding, schema=SCHEMA, text_fields=TEXT_FIELDS):
    """Отбрасывает разбор с пропущенными полями, пустым текстом или неверной уверенностью."""
    if (
        not isinstance(finding, dict)
        or set(finding) != set(schema["required"])
        or finding["confidence"] not in ("supported", "insufficient")
        or any(
            not isinstance(finding[k], str) or not finding[k].strip()
            for k in text_fields
        )
    ):
        raise OllamaError("Модель вернула неполный разбор.")


def render(finding: dict, event_url: str) -> str:
    """Собирает из проверенных полей комментарий для дежурного со ссылкой на событие."""
    certainty = (
        "данные подтверждают гипотезу"
        if finding["confidence"] == "supported"
        else "причина требует проверки"
    )
    return "\n".join(
        [
            f"Первичный разбор · {certainty}",
            "Наблюдение — " + finding["observation"],
            "Гипотеза — " + finding["hypothesis"],
            "Следующий шаг — " + finding["next_step"],
            "Событие — " + event_url,
        ]
    )


def save_draft(result: dict, directory: Path) -> Path:
    """Заменяет черновик задачи целиком, чтобы при повторе не появлялись дубликаты."""
    destination = directory / (result["issue_key"] + ".json")
    write_atomic(destination, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return destination


def write_atomic(path: Path, text: str) -> None:
    """Сначала записывает временный файл, чтобы при сбое сохранить предыдущий результат."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(text)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
