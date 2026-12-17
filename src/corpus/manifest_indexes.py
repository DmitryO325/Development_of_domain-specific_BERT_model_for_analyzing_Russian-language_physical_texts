"""Временные индексы одного прохода по реестрам без изменения исходных записей."""

from __future__ import annotations

from typing import Any


def active_decisions_by_key(
    decisions: dict[str, dict[str, Any]], excluded_ids: set[str],
) -> dict[str, list[dict[str, Any]]]:
    """Сгруппировать решения по ключу, сохранив порядок и все совпадения."""

    grouped: dict[str, list[dict[str, Any]]] = {}

    for decision_id, decision in decisions.items():
        if decision_id not in excluded_ids:
            grouped.setdefault(decision["decision_key"], []).append(decision)

    return grouped


def active_decisions_by_subject(
    decisions: dict[str, dict[str, Any]], excluded_ids: set[str],
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Разделить тип субъекта, его ID и операцию без потери разных статусов."""

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    for decision_id, decision in decisions.items():
        if decision_id not in excluded_ids:
            key = (decision["subject_type"], decision["subject_id"], decision["operation"])
            grouped.setdefault(key, []).append(decision)

    return grouped


def retrievals_by_work(
    retrieval_events: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Собрать отсортированные ID только событий с явным контекстом работы."""

    grouped: dict[str, list[str]] = {}

    for retrieval_id, event in retrieval_events.items():
        if event["request_context_type"] == "work":
            grouped.setdefault(event["request_context_id"], []).append(retrieval_id)

    for retrieval_ids in grouped.values():
        retrieval_ids.sort()

    return grouped
