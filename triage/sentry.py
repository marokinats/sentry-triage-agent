"""Чтение и отбор технических сведений из событий Sentry."""

from datetime import datetime, timedelta, timezone
import getpass
import os
import re
import sys
from urllib.parse import urlsplit

from .sources import clean, request, run_command


def token():
    """Получает токен из окружения или из ранее созданной записи macOS."""
    if secret := os.getenv("SENTRY_AUTH_TOKEN", "").strip():
        return secret
    if sys.platform == "darwin":
        result = run_command(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-a",
                getpass.getuser(),
                "-s",
                "sentry-triage-local",
                "-w",
            ],
            text=True,
        )
        if not result.returncode and result.stdout.strip():
            return result.stdout.strip()
    raise ValueError(
        "Нужен токен Sentry с event:read в Связке ключей или SENTRY_AUTH_TOKEN."
    )


def validation(error, title):
    """Сохраняет путь поля и тип из исключения валидации без входных значений."""
    value = error.get("value") or ""
    if error.get("type") == "ResponseValidationError":
        loc = re.search(r"""['"]loc['"]:\s*\((['"\w, ]+)\)""", value)
        code = re.search(r"""['"]type['"]:\s*['"](\w+)['"]""", value)
        if loc and code:
            path = ".".join(re.findall(r"\w+", loc[1]))
            detail = f"ResponseValidationError: ошибка валидации ответа сервера, {path}, {code[1]}"
            if re.search(r"""['"]input['"]:\s*-?\d+\s*[,}]""", value):
                detail += ", получено целое число"
            elif re.search(r"""['"]input['"]:\s*None\s*[,}]""", value):
                detail += ", получено None"
            return clean(detail)
    if error.get("type") == "ValidationError":
        field = re.search(r"\n([\w.]+)\s+[^\[]*\[type=(\w+),", value)
        actual = re.search(r"input_type=(\w+)", value)
        if field and actual:
            return clean(
                f"{title} · поле {field[1]}, {field[2]}, input_type={actual[1]}"
            )
    return title


def event(raw):
    """Оставляет только сведения об ошибке, координаты кадров и статусы запросов."""
    tags = {t["key"]: t["value"] for t in raw.get("tags", [])}
    release = raw.get("release") or tags.get("release")
    if isinstance(release, dict):
        release = release.get("version")
    title = clean(raw.get("title") or raw.get("message"))
    frames, trail = [], []
    for entry in raw.get("entries", []):
        data = entry.get("data") or {}
        if entry["type"] in ("breadcrumbs", "breadcrumb"):
            for row in data.get("values", []):
                info = row.get("data") or {}
                method, status = info.get("method"), str(info.get("status_code", ""))
                if method in ("GET", "POST", "PUT", "DELETE", "PATCH") and re.fullmatch(
                    r"\d{3}", status
                ):
                    trail.append({"message": f"{method} → {status}"})
        if entry["type"] not in ("stacktrace", "exception"):
            continue
        for exc in (
            data.get("values", [])
            if entry["type"] == "exception"
            else [{"stacktrace": data}]
        ):
            title = validation(exc, title)
            for frame in (exc.get("stacktrace") or {}).get("frames") or []:
                name = urlsplit(frame.get("filename") or "").path
                line = frame.get("lineNo")
                if name and isinstance(line, int) and line > 0:
                    frames.append(
                        {
                            "filename": name[-220:],
                            "lineNo": line,
                            "function": clean(frame.get("function"))[:80],
                            "inApp": bool(frame.get("inApp")),
                        }
                    )
    return {
        "eventID": raw["eventID"],
        "groupID": str(raw["groupID"]),
        "dateCreated": raw["dateCreated"],
        "release": release if re.fullmatch(r"[\w.@+-]{1,100}", release or "") else None,
        "title": title,
        "transaction": clean(tags.get("transaction") or raw.get("culprit")),
        "entries": [
            {
                "type": "exception",
                "data": {"values": [{"stacktrace": {"frames": frames[-35:]}}]},
            },
            {"type": "breadcrumbs", "data": {"values": trail[-5:]}},
        ],
    }


def load_events(fields, config):
    """Выбирает событие по ссылке или до трёх событий группы на момент создания задачи."""
    host, org = config["sentry"].rstrip("/"), config["organization"]
    links = re.findall(
        re.escape(host)
        + rf"/(?:organizations/{re.escape(org)}/)?issues/(\d+)(?:/events/([a-fA-F0-9]{{32}}))?(?=[/?#\s\]|),.]|$)",
        fields.get("description") or "",
    )
    ids = {eid.lower() for _, eid in links if eid}
    if len({group for group, _ in links}) != 1 or len(ids) > 1:
        raise ValueError(
            "Нужна однозначная ссылка на группу или событие настроенного Sentry."
        )
    group, selected = links[0][0], next(iter(ids), None)
    end = datetime.fromisoformat(fields["created"]).astimezone(timezone.utc)
    start = end - timedelta(days=30)
    base = f"{host}/api/0/organizations/{org}/issues/{group}/"
    secret = token()
    if selected:
        rows = [request(base + f"events/{selected}/", token=secret)]
    else:
        rows = request(
            base + "events/",
            token=secret,
            params={
                "start": start.isoformat(),
                "end": end.isoformat(),
                "full": "true",
                "per_page": 5,
            },
        )
    events = []
    for raw in rows:
        eid = raw["eventID"].lower()
        if (
            str(raw["groupID"]) != group
            or not re.fullmatch("[a-f0-9]{32}", eid)
            or (selected and eid != selected)
        ):
            raise ValueError("Событие не соответствует ссылке Jira.")
        timestamp = datetime.fromisoformat(raw["dateCreated"])
        if timestamp <= end and (selected or timestamp >= start):
            events.append(event(raw))
    if not events:
        raise ValueError(
            "До даты создания задачи доступных событий нет. Проверьте срок хранения."
        )
    events.sort(
        key=lambda row: datetime.fromisoformat(row["dateCreated"]), reverse=True
    )
    head = events[0]
    if head["release"] and "@" not in head["release"]:
        project = re.search(r"(?im)^Project:\s*([\w.-]+)", fields["description"])
        head["project"] = (
            project[1] if project else request(base, token=secret)["project"]["slug"]
        )
    return events[:3]
