# Первичный разбор ошибок Sentry

По ключу задачи Jira агент готовит черновик комментария для дежурного инженера. В нём указаны симптом, возможная причина, ссылки на события и следующий шаг.

Проект работает локально на синтетических данных из [demo/cases](demo/cases/). Черновики сохраняются на диске. В Jira ничего не отправляется.

## Режимы работы

- **Базовое решение (Baseline)** — Qwen получает описание задачи и последнее событие Sentry и отвечает за один вызов.
- **Агент с инструментами (Agent+Tools)** — Qwen выбирает, что проверить. Программа читает код релиза, действия пользователя или другие события и передаёт данные модели.

## Установка

Установите Python 3.12. На macOS и Linux выполните в корне проекта следующие команды.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

В новом терминале повторите `source .venv/bin/activate`.

## Проверка без модели

```sh
python -m unittest discover -s tests
python -m eval.score --gate agent
```

На [сохранённых ответах](artifacts/eval/) Agent+Tools прошёл 49 из 60 проверок, Baseline — 8 из 60. Критерии и разбор ошибок приведены в [отчёте](REPORT.md).

## CI в GitHub Actions

При `push`, открытии и обновлении pull request [CI](.github/workflows/ci.yml) запускает тесты и проверяет качество Agent+Tools без Ollama. Результаты доступны в **Actions → CI**. Когда файл проверки появится в основной ветке, там же можно запустить её вручную через **Run workflow**.

Для допуска нужны минимум 48 успешных попыток из 60 и отсутствие критических нарушений. Если хеши кода или данных расходятся с манифестом, проверка останавливается. Чтобы повторить все проверки локально, выполните `python -m pip install -r requirements-mlflow.txt`, затем [команды проверки](#проверка-без-модели).

## Разбор задачи

Установите и запустите [Ollama](https://ollama.com/download). При первом запуске скачайте модель командой `ollama pull qwen3:8b` (около 5,2 ГБ).

```sh
python -m triage DEMO-2 --agent
python -m triage DEMO-2 --baseline
```

Результат появится в терминале. Каждый режим сохраняет свой черновик в `.runtime/agent/DEMO-2.json` или `.runtime/baseline/DEMO-2.json`.

## Запуск FastAPI

```sh
python -m uvicorn api:app --host 127.0.0.1 --port 8000 --no-access-log
```

Откройте [Swagger UI](http://127.0.0.1:8000/docs) или отправьте запрос в терминале.

```sh
curl -sS http://127.0.0.1:8000/ask \
  -H 'Content-Type: application/json' \
  -d '{"issue_key":"DEMO-2"}'
```

`POST /ask` запускает Agent+Tools и возвращает `issue_key`, `comment`, `version` и `request_id`. Для поиска запроса в журнале сервиса используйте `request_id`. Доступность сервиса проверяется через `GET /health`, версия и модель — через `GET /version`.

При ошибке 422 проверьте ключ и данные задачи. При ошибке 503 проверьте, запущена ли Ollama и есть ли `qwen3:8b` в выводе `ollama list`.

## FastAPI в Docker

Запустите Docker Desktop и Ollama с `qwen3:8b` на компьютере. Освободите порт 8000. Из корня проекта выполните команды для сборки образа `sentry-triage-agent:local` и проверки на `DEMO-2`.

```sh
docker compose up -d --build --wait api
docker compose exec -T api python < tests/smoke_docker.py
```

Сервис доступен в том же [Swagger UI](http://127.0.0.1:8000/docs). Для просмотра журнала используйте `docker compose logs api`. Команда `docker compose stop api` остановит сервис и сохранит черновики в томе `drafts`.

## Мониторинг и откат

В [Swagger UI](http://127.0.0.1:8000/docs) отправьте `POST /feedback` с `request_id` из ответа `/ask` и полем `helpful`. Укажите `true`, если разбор помог выбрать следующий шаг, иначе `false`.

[Сводку по версиям](monitor.py) можно получить из журнала запущенного API или из примера в репозитории.

```sh
docker compose logs --no-color --no-log-prefix api | python -m monitor
python -m monitor < artifacts/monitoring/requests.jsonl
```

Для проверки отката запустите текущий API в Docker и выполните [инструкцию возврата к предыдущей версии](REPORT.md#откат-api).

## Новая оценка качества

Для запуска нужны Git и работающая Ollama с моделью. Оба режима выполнят по три попытки на каждой из [20 задач](eval/cases.jsonl), всего 120 попыток.

```sh
python -m eval.run --out .runtime/eval
```

Следить за прогрессом можно в отдельном терминале командой `python -m eval.progress --watch`. После завершения подготовьте файл оценок.

```sh
python -m eval.score --results .runtime/eval --init-reviews
```

Заполните `passed` и `reason` в `.runtime/eval/reviews.jsonl` по [правилам оценки](eval/protocol.md). Затем проверьте результат.

```sh
python -m eval.score --results .runtime/eval --gate agent
```

## Сравнение в MLflow

[Сводка сравнения](artifacts/mlflow.json) содержит метрики, идентификаторы двух запусков и версию в реестре. Чтобы повторить сравнение локально, выполните команды в активированном окружении.

```sh
python -m pip install -r requirements-mlflow.txt
python -m eval.track
mlflow ui --backend-store-uri .runtime/mlruns --host 127.0.0.1 --port 5001
```

Откройте [MLflow](http://127.0.0.1:5001) и выберите эксперимент `sentry-triage`. Каждый запуск `eval.track` создаёт две записи по [сохранённым ответам](artifacts/eval/) без обращения к Qwen. Для новой серии укажите `--results .runtime/eval` после заполнения оценок.

В разделе Models появится версия `sentry-triage-agent`, если Agent+Tools прошёл проверку. В реестре хранятся код и примеры задач. Для выполнения разбора нужна локальная Ollama с `qwen3:8b`.

## Проверка выпуска в Airflow

Запустите Docker Desktop. Из корня проекта запустите Airflow Standalone. [DAG `sentry_triage`](dags/sentry_triage.py) использует сохранённые ответы, поэтому Ollama не нужна.

```sh
docker compose up -d airflow
```

Дождитесь открытия [Airflow](http://127.0.0.1:8080). Войдите как `admin`. Пароль для локального входа покажет команда

```sh
docker compose exec -T airflow cat /opt/airflow/standalone_admin_password.txt
```

1. Откройте [sentry_triage](http://127.0.0.1:8080/dags/sentry_triage/grid) и нажмите [▶ Trigger DAG](artifacts/airflow/success.png) справа вверху.
2. В поле [«Режим разбора»](artifacts/airflow/trigger.png) выберите **Agent+Tools** и нажмите **Trigger**. Откройте **Graph**. Когда все четыре шага станут зелёными, ZIP будет доступен в `.runtime/pipeline/`.
3. Запустите **Baseline**. Шаг `validate` должен завершиться ошибкой. Нажмите на него и откройте **Logs**, чтобы увидеть причину.
4. Повторите **Agent+Tools**. Во вкладке **XCom** шага `publish` проверьте, что `reused` равно `true`.

Команда `docker compose stop airflow` останавливает Airflow и сохраняет историю. Для запуска [тех же шагов](pipeline.py) без интерфейса выполните `python -m pipeline` в активированном окружении.
