"""Ручной запуск проверки Agent+Tools или Baseline через Airflow."""

from datetime import datetime, timezone

from airflow import DAG
from airflow.decorators import task
from airflow.models.param import Param

import pipeline
from triage.draft import MODE_NAMES

with DAG(
    dag_id="sentry_triage",
    start_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    schedule=None,
    catchup=False,
    is_paused_upon_creation=False,
    max_active_runs=1,
    params={
        "variant": Param(
            "agent",
            type="string",
            title="Режим разбора",
            enum=list(MODE_NAMES),
            values_display=MODE_NAMES,
        )
    },
) as dag:
    inputs = task(pipeline.prepare)("{{ params.variant }}")
    report = task(pipeline.evaluate)(inputs)
    approved = task(pipeline.validate)(report)
    release = task(pipeline.publish)(approved)
