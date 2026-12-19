"""Обмен запросами и ответами с локальной моделью через Ollama."""

from http.client import HTTPConnection, HTTPException
import json
import os
from time import monotonic

MODEL = "qwen3:8b"


class OllamaError(RuntimeError):
    """Локальная модель недоступна или вернула ответ, который нельзя использовать."""


class OllamaUnavailable(OllamaError):
    """Сбой сервера или отсутствие модели, при котором прогон можно продолжить позже."""


def _request(path: str, payload: dict | None = None) -> dict:
    """Запрашивает JSON у Ollama и переводит сетевые ошибки в понятные сообщения."""
    host = os.getenv("TRIAGE_OLLAMA_HOST", "127.0.0.1")
    conn = HTTPConnection(host, 11434, timeout=180)
    try:
        if payload is None:
            conn.request("GET", path)
        else:
            conn.request(
                "POST",
                path,
                json.dumps(payload).encode(),
                {"Content-Type": "application/json"},
            )
        response = conn.getresponse()
        if response.status != 200:
            raise OllamaUnavailable(f"Ollama вернул HTTP {response.status} для {path}.")
        body = json.loads(response.read())
        if not isinstance(body, dict):
            raise OllamaError("Ollama вернул ответ неожиданного формата.")
        return body
    except TimeoutError as exc:
        raise OllamaUnavailable("Истекло время ожидания ответа Ollama.") from exc
    except (OSError, HTTPException) as exc:
        raise OllamaUnavailable(
            "Ollama недоступна. Проверьте TRIAGE_OLLAMA_HOST и запустите ollama serve."
        ) from exc
    except ValueError as exc:
        raise OllamaError("Ollama вернул повреждённый JSON.") from exc
    finally:
        conn.close()


def local_model() -> dict:
    """Находит установленную модель и проверяет наличие её идентификатора."""
    tags = _request("/api/tags").get("models")
    if not isinstance(tags, list) or any(not isinstance(tag, dict) for tag in tags):
        raise OllamaError("Ollama вернул некорректный список моделей.")
    model = next((tag for tag in tags if tag.get("name") == MODEL), None)
    if not model or not model.get("digest"):
        raise OllamaUnavailable(
            f"Локальная модель {MODEL} не найдена. Выполните ollama pull {MODEL}."
        )
    return model


def check_local_model() -> None:
    """До чтения Jira исключает удалённый сервер и облачную модель Ollama."""
    if os.getenv("TRIAGE_OLLAMA_HOST", "127.0.0.1") != "127.0.0.1":
        raise ValueError("Для рабочих данных требуется локальная Ollama на 127.0.0.1.")
    model = local_model()
    details = _request("/api/show", {"model": MODEL})
    if (
        model.get("remote_host")
        or details.get("remote_host")
        or details.get("remote_model")
    ):
        raise ValueError("Облачные модели отключены для рабочих данных.")


def generate(messages: list[dict], schema: dict, seed: int) -> tuple[dict, dict]:
    """Вызывает локальную модель по схеме и возвращает ответ, параметры, время и число токенов."""
    digest = local_model()["digest"]
    options = {"seed": seed, "temperature": 0.15, "num_ctx": 4096, "num_predict": 640}
    start = monotonic()
    response = _request(
        "/api/chat",
        {
            "model": MODEL,
            "stream": False,
            "think": False,
            "messages": messages,
            "format": schema,
            "options": options,
        },
    )
    latency_ms = round(1000 * (monotonic() - start))
    if response.get("done") is not True or response.get("done_reason") == "length":
        raise OllamaError("Ollama завершил генерацию до получения полного разбора.")
    try:
        finding = json.loads(response["message"]["content"])
        tokens = [response["prompt_eval_count"], response["eval_count"]]
        if any(type(count) is not int or count < 0 for count in tokens):
            raise ValueError("Некорректное число токенов")
    except (TypeError, KeyError, ValueError) as exc:
        raise OllamaError(
            "В ответе Ollama отсутствует корректный JSON-разбор или счётчики токенов."
        ) from exc
    return finding, {
        "model": MODEL,
        "model_digest": digest,
        "options": options,
        "latency_ms": latency_ms,
        "input_tokens": tokens[0],
        "output_tokens": tokens[1],
    }


def ask(prompt: str, data: dict, schema: dict, seed: int):
    """Разделяет инструкцию и данные задачи в сообщениях перед вызовом модели."""
    return generate(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        schema,
        seed,
    )
