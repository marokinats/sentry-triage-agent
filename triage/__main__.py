"""Командная строка для просмотра задачи и запуска разбора."""

import argparse
import json
import subprocess
import tomllib
from pathlib import Path

from . import investigate
from .baseline import run_baseline
from .draft import save_draft, write_atomic
from .fixtures import FixtureError, app_frame, load_case, sentry_group
from .ollama import OllamaError


def main() -> None:
    """Показывает события задачи или сохраняет черновик в режиме Baseline либо Agent+Tools."""
    parser = argparse.ArgumentParser(
        prog="python -m triage",
        description="Показать данные задачи или подготовить черновик разбора ошибки Sentry.",
    )
    parser.add_argument("issue_key", help="Ключ задачи Jira, например DEMO-1")
    parser.add_argument(
        "--source",
        choices=("local", "jira"),
        default="local",
        help="Источник Agent+Tools. По умолчанию local читает примеры из demo/cases",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--baseline",
        action="store_true",
        help="Baseline — подготовить черновик за один вызов модели",
    )
    mode.add_argument(
        "--agent",
        action="store_true",
        help="Agent+Tools — собрать дополнительные данные и подготовить черновик",
    )
    parser.add_argument(
        "--seed", type=int, default=11, help="Seed генерации (по умолчанию 11)"
    )
    args = parser.parse_args()
    if args.source == "jira" and not args.agent:
        parser.error("Для --source jira укажите --agent.")
    try:
        if args.agent or args.baseline:
            if args.agent:
                key = (
                    args.issue_key.upper() if args.source == "jira" else args.issue_key
                )
                result = investigate(key, args.seed, source=args.source)
                directory = Path(".runtime/agent")
                print(
                    "Ход разбора — "
                    + " → ".join(step["action"] for step in result["trace"])
                )
            else:
                result = run_baseline(args.issue_key, args.seed)
                directory = Path(".runtime/baseline")
            if args.source == "jira":
                from .jira import RUNTIME

                path = RUNTIME / "jira" / (result["issue_key"] + ".md")
                write_atomic(path, result["comment"] + "\n")
            else:
                path = save_draft(result, directory)
            print(result["comment"])
            metrics = result["metrics"]
            print(
                f'\nВход / выход: {metrics["input_tokens"]} / {metrics["output_tokens"]} токенов. '
                f'Время вызова: {metrics["latency_ms"] / 1000:.2f} с.'
            )
            print(f"Черновик: {path}")
            return
        case = load_case(args.issue_key)
    except FixtureError as exc:
        parser.exit(2, f"{exc}\n")
    except FileNotFoundError as exc:
        parser.exit(1, f"Не найден файл или программа {exc.filename}.\n")
    except (KeyError, TypeError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        parser.exit(1, "Проверьте формат настроек и ответа сервиса.\n")
    except subprocess.SubprocessError:
        parser.exit(1, "Не удалось выполнить команду чтения данных.\n")
    except (OllamaError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")

    fields = case["jira"]["fields"]
    group = sentry_group(fields["description"], case["sentry_url"])
    print(f'{args.issue_key} · {fields["summary"]}')
    print(f'Группа Sentry {group} · событий {len(case["events"])}')
    for event in case["events"]:
        frame = app_frame(event)
        print(f'{event["dateCreated"]}  {event["title"]}')
        if frame:
            print(f'  {frame["filename"]}:{frame["lineNo"]} · {frame["function"]}')


if __name__ == "__main__":
    main()
