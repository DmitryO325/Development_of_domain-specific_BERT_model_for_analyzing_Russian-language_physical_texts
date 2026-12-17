"""Временные индексы одного прохода по реестрам без изменения исходных записей."""

from __future__ import annotations

from typing import Any


def rights_subjects(work: dict[str, Any] | None, artifact: dict[str, Any] | None) -> set[str]:
    """Собрать идентификаторы областей работы и артефакта для отбора прав."""

    subjects: set[str] = set()
    if work is not None:
        subjects.update((work["source_id"], work["source_group_id"], work["work_id"]))
        subjects.update(work.get("work_aliases", []))
        if work.get("journal_id") is not None:
            subjects.add(work["journal_id"])

    if artifact is not None:
        subjects.add(artifact["artifact_record_id"])
        if artifact.get("artifact_id") is not None:
            subjects.add(artifact["artifact_id"])

    return subjects


class HistoricalRecordsBySubject:
    """Выбирать записи по субъектам вместе с полными цепочками их замены."""

    def __init__(
        self, records: dict[str, dict[str, Any]], subject_field: str, previous_field: str,
    ) -> None:
        """Разделить независимые записи по субъектам и запомнить участников замен."""

        self._records = records
        self._order = {identifier: position for position, identifier in enumerate(records)}
        self._related: dict[str, set[str]] = {}
        self._by_subject: dict[str, set[str]] = {}

        for identifier, record in records.items():
            self._by_subject.setdefault(record[subject_field], set()).add(identifier)
            previous = record.get(previous_field)

            if previous in records:
                # Последующая запись может отозвать право, даже если у неё указана другая область.
                self._related.setdefault(identifier, set()).add(previous)
                self._related.setdefault(previous, set()).add(identifier)

    def select(self, subjects: set[str]) -> dict[str, dict[str, Any]]:
        """Сохранить порядок и все версии, способные повлиять на результат."""

        identifiers: set[str] = set()
        for subject in subjects:
            identifiers.update(self._by_subject.get(subject, ()))

        pending = list(identifiers)
        while pending:
            for relative in self._related.get(pending.pop(), ()):
                if relative not in identifiers:
                    identifiers.add(relative)
                    pending.append(relative)

        return {
            identifier: self._records[identifier]
            for identifier in sorted(identifiers, key=self._order.__getitem__)
        }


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
