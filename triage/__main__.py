"""Командная строка для просмотра задачи и запуска разбора."""

import argparse
from pathlib import Path

from . import investigate
from .baseline import run_baseline
from .draft import save_draft
from .fixtures import FixtureError, app_frame, load_case, sentry_group
from .ollama import OllamaError


def main() -> None:
    """Показывает события задачи или сохраняет черновик в режиме Baseline либо Agent+Tools."""
    parser = argparse.ArgumentParser(
        description="Показать данные задачи или подготовить черновик разбора ошибки Sentry."
    )
    parser.add_argument("issue_key", help="Ключ задачи Jira, например DEMO-1")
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
    try:
        if args.agent or args.baseline:
            if args.agent:
                result = investigate(args.issue_key, args.seed)
                directory = Path(".runtime/agent")
                print(
                    "Ход разбора — "
                    + " → ".join(step["action"] for step in result["trace"])
                )
            else:
                result = run_baseline(args.issue_key, args.seed)
                directory = Path(".runtime/baseline")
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
    except (OllamaError, OSError) as exc:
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
