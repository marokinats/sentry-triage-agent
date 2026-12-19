"""Чтение фрагментов приложения по точной ревизии из Sentry."""

import base64
import json
from pathlib import Path
import re
from urllib.parse import quote

from .sources import run_command


def api(repo, path, config):
    """Выполняет запрос чтения через профиль tea без передачи токена в аргументах."""
    result = run_command(
        [
            "tea",
            "api",
            "--login",
            config["login"],
            "--repo",
            repo,
            f"repos/{repo}/{path}",
        ],
        text=True,
        timeout=25,
    )
    if result.returncode:
        if "404" in result.stderr or "not found" in result.stderr.lower():
            return None
        raise ValueError("Forgejo недоступен. Проверьте подключение и профиль tea.")
    return json.loads(result.stdout)


def revision(event, config):
    """Сопоставляет релиз с разрешённым репозиторием и проверяет тег или SHA."""
    project, _, version = (event["release"] or "").rpartition("@")
    repo = config["repos"].get(project or event.get("project"))
    if not repo or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or ".." in repo:
        return None
    if (
        not re.fullmatch(r"[\w+-][\w.+-]{0,84}", version)
        or ".." in version
        or version in ("main", "master")
    ):
        return None
    if re.fullmatch("[0-9a-f]{40}", version):
        result = api(repo, "git/commits/" + version, config)
        sha = version if result and result["sha"] == version else None
    else:
        tag = api(repo, "tags/" + quote(version, safe=""), config)
        sha = tag["commit"]["sha"] if tag and tag["name"] == version else None
    if sha and re.fullmatch("[a-f0-9]{40}", sha):
        return repo, sha
    return None


def source_path(name, project):
    """Ограничивает поиск путями приложения из стека и исключает зависимости."""
    name = name.replace(r"\_", "_").replace("\\", "/").replace("/./", "/").strip("/")
    if ".." in name.split("/") or "node_modules" in name.split("/"):
        return None
    for root in ("src", project):
        match = re.search(
            rf"(?:^|/)({re.escape(root)}/(?:[\w-][\w.-]*/)*[\w-][\w.-]*\.(?:py|tsx?|jsx?))$",
            name,
        )
        if match:
            return match[1]


def locations(event, description, project):
    """Сначала берёт строки ближайших к исключению кадров, затем стек из Jira."""
    points = {}
    frames = event["entries"][0]["data"]["values"][0]["stacktrace"]["frames"]
    for frame in reversed(frames):
        if file := source_path(frame["filename"], project):
            points.setdefault(file, []).append(frame["lineNo"])
    if not points:
        for name, line in re.findall(
            r"([\w./\\-]+) in [^\n]+? at line (\d+)", description
        ):
            if file := source_path(name, project):
                points.setdefault(file, []).append(int(line))
    return points


def find_models(local, sha, project, text, route):
    """Ищет в данном коммите Python-модели по сочетанию полей и имени класса."""
    names = re.findall(r"\b[a-z][a-zA-Z0-9]*[A-Z][a-zA-Z0-9]*\b", text)
    terms = [word + ":" for word in dict.fromkeys(names)][:6]
    terms.extend("class " + n for n in re.findall(r"\b[A-Z]\w*DTO\b", text)[:1])
    if route.startswith("/") and len(route) > 10:
        terms.append(route)
    if not terms:
        return {}
    args = [item for term in terms for item in ("-e", term)]
    result = run_command(
        ["git", "grep", "-n", "-F", *args, sha, "--", f"{project}/*.py"],
        cwd=local,
        text=True,
        timeout=15,
    )
    matches, points = {}, {}
    for row in result.stdout.splitlines():
        _, file, line, statement = row.split(":", 3)
        if source_path(file, project) == file:
            matches.setdefault(file, set()).update(p for p in terms if p in statement)
            points.setdefault(file, []).append(int(line))
    best = max(map(len, matches.values()), default=0)
    winners = [file for file, found in matches.items() if len(found) == best]
    routes = [file for file, found in matches.items() if route in found]
    if len(routes) == 1 and routes[0] not in winners:
        winners.extend(routes)
    return {name: points[name] for name in winners} if len(winners) <= 2 else {}


def snippets(event, fields, config):
    """Читает проверенный коммит из локального Git или по API без переключения ветки."""
    ref = revision(event, config)
    if not ref:
        return {}, None
    repo, sha = ref
    project = repo.split("/")[1]
    local = Path(config["clones"]).expanduser() / project
    cached = (local / ".git").exists() and run_command(
        ["git", "cat-file", "-e", sha + "^{commit}"],
        cwd=local,
        timeout=10,
    ).returncode == 0
    points = locations(event, fields["description"], project)
    if cached and "validation" in event["title"].lower():
        models = find_models(
            local,
            sha,
            project,
            event["title"] + " " + fields["summary"],
            event["transaction"],
        )
        points = {**models, **points}
    files = {}
    budget = 3400
    for file, lines in list(points.items())[:6]:
        if cached:
            result = run_command(
                ["git", "show", f"{sha}:{file}"],
                cwd=local,
                timeout=10,
            )
            if result.returncode:
                continue
            content = result.stdout
        else:
            blob = api(repo, f"contents/{quote(file)}?ref={sha}", config)
            if not blob or blob.get("path") != file or blob.get("type") != "file":
                continue
            content = base64.b64decode(blob["content"])
        code = content.decode("utf-8", errors="replace").splitlines()
        radius = 6 if len(lines) < 3 else 3
        numbers = {
            i
            for line in list(dict.fromkeys(lines))[:4]
            if 1 <= line <= len(code)
            for i in range(max(1, line - radius), min(len(code), line + radius) + 1)
        }
        if numbers:
            fragment = "\n".join(f"{i} {code[i-1][:160]}" for i in sorted(numbers))
            if len(fragment) > budget:
                continue
            files[file] = fragment
            budget -= len(fragment)
        if len(files) == 3 or budget < 200:
            break
    return files, f"{config['forgejo'].rstrip('/')}/{repo}/src/commit/{sha}"
