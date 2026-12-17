"""Области действия прав, условия и выбор оснований для операций с материалами."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from .manifest_types import PROJECT_SUBJECT_ID, SCOPE_SPECIFICITY, ManifestError


def _right_is_expired(record: dict[str, Any]) -> bool:
    """Проверить, истёк ли срок действия записи о правах."""

    expires = record.get("rights_expires_at")
    return bool(expires and date.fromisoformat(expires) < date.today())


def _superseded_at(
    records: dict[str, dict[str, Any]],
    available: dict[str, dict[str, Any]],
    previous_field: str,
) -> set[str]:
    """Учесть всю цепочку замены, не оживляя более старого предка."""

    superseded: set[str] = set()

    for record in available.values():
        previous = record.get(previous_field)
        visited: set[str] = set()

        while previous is not None and previous not in visited:
            visited.add(previous)
            superseded.add(previous)
            previous = records.get(previous, {}).get(previous_field)

    return superseded


def active_condition_fulfilments(
    fulfilments: dict[str, dict[str, Any]],
    *,
    at: datetime | None = None,
    known_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Выбрать действующие и неотозванные выполнения условий."""

    reference_time = at or datetime.now(timezone.utc)
    knowledge_time = known_at or reference_time
    available = {
        record_id: item
        for record_id, item in fulfilments.items()
        if datetime.fromisoformat(
            item["created_at"].replace("Z", "+00:00")
        ) <= knowledge_time
        and datetime.fromisoformat(
            item["satisfied_at"].replace("Z", "+00:00")
        ) <= reference_time
    }
    superseded = _superseded_at(
        fulfilments, available, "supersedes_fulfilment_id"
    )
    active: list[dict[str, Any]] = []

    for fulfilment_id, fulfilment in available.items():
        if fulfilment_id in superseded or fulfilment["status"] != "satisfied":
            continue

        expires_at = fulfilment.get("expires_at")

        if expires_at:
            expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))

            if expires < reference_time:
                continue

        active.append(fulfilment)

    return active


def condition_subject_applies(
    fulfilment: dict[str, Any],
    work: dict[str, Any],
    artifact: dict[str, Any],
) -> bool:
    """Проверить применимость выполнения условия к одному артефакту."""

    subject_type = fulfilment["subject_type"]
    subject_id = fulfilment["subject_id"]

    if subject_type == "project":
        return subject_id == PROJECT_SUBJECT_ID

    if subject_type == "source":
        return subject_id in {work["source_id"], work["source_group_id"]}

    if subject_type == "work":
        return subject_id in {work["work_id"], *work.get("work_aliases", [])}

    if subject_type == "artifact":
        return subject_id in {
            artifact["artifact_record_id"],
            artifact.get("artifact_id"),
        }

    return subject_id in {
        item["retrieval_id"] for item in artifact.get("retrievals", [])
    }


def event_context(
    event: dict[str, Any],
    works: dict[str, dict[str, Any]],
    artifacts: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Найти работу и артефакт, задающие контекст события получения."""

    context_type = event["request_context_type"]
    context_id = event["request_context_id"]

    if context_type == "artifact":
        artifact = artifacts.get(context_id)
        work = works.get(artifact["work_id"]) if artifact else None
        return work, artifact

    if context_type == "work":
        return works.get(context_id), None

    return None, None


def right_applies_to_event(
    right: dict[str, Any],
    event: dict[str, Any],
    work: dict[str, Any] | None,
    artifact: dict[str, Any] | None,
    *,
    source_group_ids: set[str] | None = None,
) -> bool:
    """Проверить область права для конкретного события получения."""

    if right["scope_type"] == "retrieval":
        return right["scope_id"] == event["retrieval_id"]

    if artifact is not None and work is not None:
        return rights_apply(right, work, artifact)

    if work is not None:
        scope_type = right["scope_type"]
        scope_id = right["scope_id"]
        expected = {
            "source_group": work["source_group_id"],
            "source": work["source_id"],
            "journal": work["journal_id"],
            "work": work["work_id"],
        }

        if scope_type == "work":
            return scope_id in {work["work_id"], *work.get("work_aliases", [])}

        if scope_type == "artifact":
            return False

        return expected[scope_type] == scope_id

    if event["request_context_type"] != "source":
        return False

    if right["scope_type"] == "source":
        return right["scope_id"] == event["request_context_id"]

    return (
        right["scope_type"] == "source_group"
        and right["scope_id"] in (source_group_ids or set())
    )


def event_source_group_ids(
    event: dict[str, Any],
) -> set[str]:
    """Вернуть явно записанную группу события уровня источника."""

    if event["request_context_type"] != "source":
        return set()

    return {event["source_group_id"]}


def condition_subject_applies_to_event(
    fulfilment: dict[str, Any],
    event: dict[str, Any],
    work: dict[str, Any] | None,
    artifact: dict[str, Any] | None,
    *,
    source_group_ids: set[str] | None = None,
) -> bool:
    """Проверить субъект выполнения условия для события получения."""

    subject_type = fulfilment["subject_type"]
    subject_id = fulfilment["subject_id"]

    if subject_type == "project":
        return subject_id == PROJECT_SUBJECT_ID

    if subject_type == "retrieval":
        return subject_id == event["retrieval_id"]

    if subject_type == "artifact":
        return artifact is not None and subject_id in {
            artifact["artifact_record_id"],
            artifact.get("artifact_id"),
        }

    if subject_type == "work":
        return work is not None and subject_id in {
            work["work_id"],
            *work.get("work_aliases", []),
        }

    if work is not None:
        return subject_id in {work["source_id"], work["source_group_id"]}

    return event["request_context_type"] == "source" and subject_id in {
        event["request_context_id"],
        *(source_group_ids or set()),
    }


def right_permits_event(
    right: dict[str, Any],
    fulfilments: dict[str, dict[str, Any]],
    event: dict[str, Any],
    work: dict[str, Any] | None,
    artifact: dict[str, Any] | None,
    *,
    at: datetime | None = None,
    known_at: datetime | None = None,
    source_group_ids: set[str] | None = None,
) -> bool:
    """Проверить разрешение права для события и его точных условий."""

    reference_time = at or datetime.now(timezone.utc)
    if not right_is_known_and_effective(right, reference_time, known_at):
        return False

    expires_at = right.get("rights_expires_at")

    if expires_at and date.fromisoformat(expires_at) < reference_time.date():
        return False

    if right["status"] == "allowed":
        return True

    if right["status"] != "conditional":
        return False

    active = active_condition_fulfilments(
        fulfilments, at=reference_time, known_at=known_at
    )

    return all(
        any(
            item["rights_record_id"] == right["rights_record_id"]
            and item["condition"] == condition
            and condition_subject_applies_to_event(
                item,
                event,
                work,
                artifact,
                source_group_ids=source_group_ids,
            )
            for item in active
        )
        for condition in right["rights_conditions"]
    )


def _conditions_satisfied_by_history(
    right: dict[str, Any],
    fulfilments: dict[str, dict[str, Any]],
    work: dict[str, Any],
    artifact: dict[str, Any],
    *,
    at: datetime | None = None,
    known_at: datetime | None = None,
) -> bool:
    """Проверить каждое точное условие по отдельному журналу."""

    active = active_condition_fulfilments(
        fulfilments, at=at, known_at=known_at
    )

    return all(
        any(
            item["rights_record_id"] == right["rights_record_id"]
            and item["condition"] == condition
            and condition_subject_applies(item, work, artifact)
            for item in active
        )
        for condition in right["rights_conditions"]
    )


def artifact_operation_time(
    artifact: dict[str, Any],
    *,
    operation: str,
    retrieval_events: dict[str, dict[str, Any]],
) -> datetime:
    """Вернуть момент фактической операции над артефактом."""

    if operation == "acquisition" and artifact["acquisition_status"] in {
        "retrieved", "recorded",
    }:
        # Инвентарный факт не служит основанием для разрешённого получения.
        permitted_outcomes = (
            {"recorded"}
            if artifact["acquisition_status"] == "recorded"
            else {"succeeded", "metadata_only"}
        )
        retrieval_times = [
            datetime.fromisoformat(
                retrieval["retrieved_at"].replace("Z", "+00:00")
            )
            for retrieval in artifact["retrievals"]
            if retrieval["retrieval_id"] in retrieval_events
            and retrieval_events[retrieval["retrieval_id"]]["outcome"]
            in permitted_outcomes
        ]

        if retrieval_times:
            return min(retrieval_times)

        raise ManifestError(
            f"Артефакт со статусом {artifact['acquisition_status']} "
            "не имеет состоявшегося события получения нужного вида"
        )

    return datetime.fromisoformat(
        artifact["updated_at"].replace("Z", "+00:00")
    )


def right_is_known_and_effective(
    right: dict[str, Any],
    at: datetime,
    known_at: datetime | None = None,
) -> bool:
    """Разделить начало действия основания и момент появления сведений о нём."""

    created_at = datetime.fromisoformat(right["created_at"].replace("Z", "+00:00"))
    effective_from = datetime.fromisoformat(
        right.get("effective_from", right["created_at"]).replace("Z", "+00:00")
    )

    return created_at <= (known_at or at) and effective_from <= at


def rights_active_at(
    rights: dict[str, dict[str, Any]],
    at: datetime,
    *,
    known_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Выбрать действовавшие права из известного на дату проверки набора."""

    available = {
        rights_id: right
        for rights_id, right in rights.items()
        if right_is_known_and_effective(right, at, known_at)
    }
    superseded = _superseded_at(rights, available, "supersedes_rights_record_id")

    return [
        right
        for rights_id, right in available.items()
        if rights_id not in superseded
    ]


def require_permitting_right(
    rights: list[dict[str, Any]],
    all_applicable_rights: list[dict[str, Any]],
    *,
    operation: str,
    artifact: dict[str, Any],
    work: dict[str, Any],
    fulfilments: dict[str, dict[str, Any]],
    artifact_record_id: str,
    errors: list[str],
) -> None:
    """Добавить ошибку, если определяющее право не разрешает операцию."""

    decisions = operation_decisions(
        all_applicable_rights,
        operation=operation,
        artifact=artifact,
    )

    if not decisions:
        errors.append(
            f"artifacts: {artifact_record_id} не имеет "
            f"применимой записи {operation}"
        )

        return

    referenced_ids = {item["rights_record_id"] for item in rights}

    if not any(item["rights_record_id"] in referenced_ids for item in decisions):
        errors.append(
            f"artifacts: {artifact_record_id} не ссылается на наиболее "
            f"конкретную запись {operation}"
        )

    if not all(
        right_permits(item, fulfilments, work, artifact)
        for item in decisions
    ):
        details: set[str] = set()

        for item in decisions:
            detail = item["status"]

            if _right_is_expired(item):
                detail += ":expired"

            elif (
                item["status"] == "conditional"
                and not _conditions_satisfied_by_history(
                    item,
                    fulfilments,
                    work,
                    artifact,
                )
            ):
                detail += ":conditions_pending"

            details.add(detail)

        errors.append(
            f"artifacts: {artifact_record_id}: операция {operation} не разрешена "
            f"определяющей записью прав (статусы: "
            f"{', '.join(sorted(details))})"
        )


def right_permits(
    right: dict[str, Any],
    fulfilments: dict[str, dict[str, Any]],
    work: dict[str, Any],
    artifact: dict[str, Any],
) -> bool:
    """Проверить, разрешает ли активная запись прав свою операцию."""

    return right_permits_at(
        right,
        fulfilments,
        work,
        artifact,
        at=datetime.now(timezone.utc),
    )


def right_permits_at(
    right: dict[str, Any],
    fulfilments: dict[str, dict[str, Any]],
    work: dict[str, Any],
    artifact: dict[str, Any],
    *,
    at: datetime,
    known_at: datetime | None = None,
) -> bool:
    """Проверить право и его условия в заданный момент истории."""

    if not right_is_known_and_effective(right, at, known_at):
        return False

    expires_at = right.get("rights_expires_at")

    if expires_at and date.fromisoformat(expires_at) < at.date():
        return False

    if right["status"] == "allowed":
        return True

    return (
        right["status"] == "conditional"
        and _conditions_satisfied_by_history(
            right,
            fulfilments,
            work,
            artifact,
            at=at,
            known_at=known_at,
        )
    )


def right_matches_operation_context(
    right: dict[str, Any],
    artifact: dict[str, Any],
    operation: str,
) -> bool:
    """Сопоставить режим права с режимом получения артефакта."""

    method = right["acquisition_method"]
    scope = right["acquisition_scope"]

    if operation != "acquisition" and method is None and scope is None:
        return True

    return (
        method == artifact.get("acquisition_method")
        and scope == artifact.get("acquisition_scope")
    )


def operation_decisions(
    rights: list[dict[str, Any]],
    *,
    operation: str,
    artifact: dict[str, Any],
) -> list[dict[str, Any]]:
    """Выбрать наиболее конкретные записи, определяющие операцию."""

    candidates = [
        item
        for item in rights
        if item["operation"] == operation
        and right_matches_operation_context(item, artifact, operation)
    ]

    if not candidates:
        return []

    def specificity(item: dict[str, Any]) -> tuple[int, int]:
        """Вычислить приоритет области и уточнения режима получения."""

        mode_specificity = int(item["acquisition_method"] is not None)
        return SCOPE_SPECIFICITY[item["scope_type"]], mode_specificity

    controlling_specificity = max(specificity(item) for item in candidates)

    return [
        item
        for item in candidates
        if specificity(item) == controlling_specificity
    ]


def event_operation_rights(
    rights: list[dict[str, Any]],
    *,
    operation: str,
    event: dict[str, Any],
) -> list[dict[str, Any]]:
    """Выбрать наиболее конкретные права для операции события получения."""

    candidates = [
        item
        for item in rights
        if item["operation"] == operation
        and (
            item["scope_type"] != "retrieval"
            or (
                item["scope_id"] == event["retrieval_id"]
                and right_matches_operation_context(item, event, operation)
            )
        )
        and (
            operation != "acquisition"
            or (
                item["acquisition_method"] == event["acquisition_method"]
                and item["acquisition_scope"] == event["acquisition_scope"]
            )
        )
    ]

    if not candidates:
        return []

    controlling_specificity = max(
        SCOPE_SPECIFICITY[item["scope_type"]] for item in candidates
    )

    return [
        item
        for item in candidates
        if SCOPE_SPECIFICITY[item["scope_type"]] == controlling_specificity
    ]


def validate_rights_supersedes(
    rights: dict[str, dict[str, Any]],
    errors: list[str],
) -> set[str]:
    """Проверить цепочки замены прав и вернуть ID заменённых записей."""

    superseded: set[str] = set()
    graph: dict[str, str] = {}
    successor_by_previous: dict[str, str] = {}

    for record_id, record in rights.items():
        previous = record.get("supersedes_rights_record_id")

        if not previous:
            continue

        if previous not in rights:
            errors.append(
                f"rights: {record_id} ссылается на отсутствующую "
                f"запись {previous!r}"
            )

            continue

        previous_record = rights[previous]

        comparable_fields = (
            "scope_type",
            "scope_id",
            "operation",
            "acquisition_method",
            "acquisition_scope",
            "derivative_scope",
        )

        if any(
            record[field] != previous_record[field]
            for field in comparable_fields
        ):
            errors.append(
                f"rights: {record_id} заменяет {previous!r} с другой областью, "
                "операцией или режимом получения"
            )

            continue

        if previous == record_id:
            errors.append(
                f"rights: {record_id} не может заменять сам себя"
            )
            continue

        previous_successor = successor_by_previous.get(previous)

        if previous_successor is not None:
            errors.append(
                f"rights: {previous!r} имеет два преемника: "
                f"{previous_successor!r} и {record_id!r}"
            )

            continue

        if date.fromisoformat(record["rights_checked_at"]) < date.fromisoformat(
            previous_record["rights_checked_at"]
        ):
            errors.append(
                f"rights: {record_id} не может заменить более позднюю "
                f"проверку {previous!r}"
            )

            continue

        created = datetime.fromisoformat(
            record["created_at"].replace("Z", "+00:00")
        )

        previous_created = datetime.fromisoformat(
            previous_record["created_at"].replace("Z", "+00:00")
        )

        if created <= previous_created:
            errors.append(
                f"rights: {record_id} должен быть создан позже "
                f"заменяемой записи {previous!r}"
            )

            continue

        superseded.add(previous)
        graph[record_id] = previous
        successor_by_previous[previous] = record_id

    for start in graph:
        seen: set[str] = set()
        current: str | None = start

        while current in graph:
            if current in seen:
                errors.append(f"rights: цикл supersedes около {current!r}")
                break

            seen.add(current)
            current = graph[current]

    return superseded


def rights_apply(
    rights: dict[str, Any], work: dict[str, Any], artifact: dict[str, Any]
) -> bool:
    """Проверить применимость области права к работе и артефакту."""

    scope_type = rights["scope_type"]
    scope_id = rights["scope_id"]

    # Право на сохранённый ответ не разрешает работу с производным файлом.
    if scope_type == "retrieval":
        return False

    expected = {
        "source_group": work["source_group_id"],
        "source": work["source_id"],
        "journal": work["journal_id"],
        "work": work["work_id"],
    }

    if scope_type == "artifact":
        return scope_id in {
            artifact["artifact_record_id"],
            artifact.get("artifact_id"),
        }

    if scope_type == "work":
        return scope_id in {work["work_id"], *work.get("work_aliases", [])}

    return expected[scope_type] == scope_id
