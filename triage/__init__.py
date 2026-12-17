"""Первичный разбор задачи Jira по событиям Sentry."""

from .agent import run_agent as investigate

__all__ = ["investigate"]
