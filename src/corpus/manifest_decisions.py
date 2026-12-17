"""Решения о получении и хранении файлов при регистрации корпуса."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from itertools import chain
from typing import Any

from . import manifest_artifacts, manifest_indexes, manifest_rights
from .manifest_io import record_sha256, sha256_bytes, sorted_records_bytes
from .manifest_revisions import records_equivalent
from .manifest_types import ManifestConflictError
from .schema_validation import SchemaCatalog


def build_operation_decisions(
    schemas: SchemaCatalog,
    *,
    current: dict[str, dict[str, dict[str, Any]]],
    snapshots: dict[str, dict[str, dict[str, Any]]],
    rights: dict[str, dict[str, Any]],
    retrieval_events: dict[str, dict[str, Any]],
    condition_fulfilments: dict[str, dict[str, Any]],
    operation_decisions: dict[str, dict[str, Any]],
    additions: list[dict[str, Any]],
    inserted: dict[str, int],
    allow_unresolved_rights: bool,
) -> None:
    """Зафиксировать решения acquisition и storage для фактических операций."""

    rights_errors: list[str] = []
    manifest_rights.validate_rights_supersedes(rights, rights_errors)

    if rights_errors:
        return

    superseded_decisions = {
        item["supersedes_decision_id"]
        for item in operation_decisions.values()
        if item.get("supersedes_decision_id")
    }
    active_by_key = manifest_indexes.active_decisions_by_key(
        operation_decisions, superseded_decisions
    )
    rights_by_subject = manifest_indexes.HistoricalRecordsBySubject(rights, "scope_id", "supersedes_rights_record_id")
    fulfilments_by_right = manifest_indexes.HistoricalRecordsBySubject(
        condition_fulfilments, "rights_record_id", "supersedes_fulfilment_id",
    )

    artifact_decisions = _artifact_decisions(
        current["artifacts"], snapshots, rights, retrieval_events, rights_by_subject, fulfilments_by_right,
        active_by_key, allow_unresolved_rights=allow_unresolved_rights,
    )
    retrieval_decisions = _retrieval_decisions(
        snapshots, retrieval_events, rights_by_subject, fulfilments_by_right, active_by_key,
    )

    # Решение о файле может понадобиться при обработке следующей записи той же партии.
    for payload in chain(artifact_decisions, retrieval_decisions):
        digest = record_sha256(payload)
        decision_id = f"operation-decision:{digest}"
        payload["decision_id"] = decision_id
        schemas.validate("operation_decisions", payload)

        existing = operation_decisions.get(decision_id)
        if existing is not None:
            if existing != payload:
                raise ManifestConflictError(
                    "operation_decisions: детерминированный ID занят другим решением"
                )

            continue

        operation_decisions[decision_id] = payload

        if decision_id not in superseded_decisions:
            active_by_key.setdefault(payload["decision_key"], []).append(payload)

        additions.append(payload)
        inserted["operation_decisions"] += 1


def _artifact_decisions(
    previous_artifacts: dict[str, dict[str, Any]],
    snapshots: dict[str, dict[str, dict[str, Any]]],
    rights: dict[str, dict[str, Any]],
    retrieval_events: dict[str, dict[str, Any]],
    rights_by_subject: manifest_indexes.HistoricalRecordsBySubject,
    fulfilments_by_right: manifest_indexes.HistoricalRecordsBySubject,
    active_by_key: dict[str, list[dict[str, Any]]],
    *,
    allow_unresolved_rights: bool,
) -> Iterator[dict[str, Any]]:
    """Определить основания получения и хранения по каждой карточке файла."""

    artifacts_by_id = {
        item["artifact_id"]: item for item in snapshots["artifacts"].values()
        if item.get("artifact_id")
    }

    for artifact_id, artifact in snapshots["artifacts"].items():
        previous_artifact = previous_artifacts.get(artifact_id)
        changed = previous_artifact is None or not records_equivalent(
            "artifacts",
            previous_artifact,
            artifact,
        )
        work = snapshots["works"].get(artifact["work_id"])

        if work is None:
            continue

        operations: list[str] = []

        acquisition_status = artifact["acquisition_status"]
        acquisition_was_recorded = (
            previous_artifact is not None
            and acquisition_status in {"retrieved", "recorded"}
            and previous_artifact["acquisition_status"] == acquisition_status
        )

        if (
            acquisition_status in {"rights_blocked", "ready", "retrieved", "recorded"}
            and not acquisition_was_recorded
            and not manifest_artifacts.is_local_pdf_text_derivative(
                artifact, artifacts_by_id, retrieval_events, rights
            )
        ):
            operations.append("acquisition")

        if artifact.get("path") is not None:
            operations.append("storage")

        for operation in operations:
            if (
                allow_unresolved_rights
                and operation == "acquisition"
                and acquisition_status == "retrieved"
                and not artifact["rights_record_ids"]
            ):
                continue

            decision_at = manifest_rights.artifact_operation_time(
                artifact,
                operation=operation,
                retrieval_events=retrieval_events,
            )

            known_at = datetime.fromisoformat(
                artifact["updated_at"].replace("Z", "+00:00")
            )
            decision = _decision_header(
                artifact, subject_type="artifact", subject_id=artifact_id, operation=operation,
                created_at=artifact["updated_at"], decision_at=decision_at.isoformat(),
            )
            active_previous = active_by_key.get(decision["decision_key"], [])

            if active_previous and not changed:
                continue

            relevant_rights = rights_by_subject.select(manifest_indexes.rights_subjects(work, artifact))
            available_rights = manifest_rights.rights_active_at(relevant_rights, decision_at, known_at=known_at)

            applicable = [
                right
                for right in available_rights
                if manifest_rights.rights_apply(right, work, artifact)
            ]
            controlling = manifest_rights.operation_decisions(
                applicable,
                operation=operation,
                artifact=artifact,
            )

            if not controlling and acquisition_status != "recorded":
                continue

            selected_rights = {
                item["rights_record_id"]: item for item in controlling
            }
            condition_fulfilments = fulfilments_by_right.select(set(selected_rights))
            active_fulfilments = [
                item
                for item in manifest_rights.active_condition_fulfilments(
                    condition_fulfilments,
                    at=decision_at,
                    known_at=known_at,
                )
                if item["rights_record_id"] in selected_rights
                and manifest_rights.condition_subject_applies(item, work, artifact)
            ]
            permitted = bool(controlling) and all(
                manifest_rights.right_permits_at(
                    right,
                    condition_fulfilments,
                    work,
                    artifact,
                    at=decision_at,
                    known_at=known_at,
                )
                for right in controlling
            )

            yield _decision_with_evidence(
                decision, controlling, selected_rights, active_fulfilments,
                permitted=permitted, previous=active_previous,
            )


def _retrieval_decisions(
    snapshots: dict[str, dict[str, dict[str, Any]]],
    retrieval_events: dict[str, dict[str, Any]],
    rights_by_subject: manifest_indexes.HistoricalRecordsBySubject,
    fulfilments_by_right: manifest_indexes.HistoricalRecordsBySubject,
    active_by_key: dict[str, list[dict[str, Any]]],
) -> Iterator[dict[str, Any]]:
    """Подготовить решения для событий получения, у которых ещё нет решения."""

    for retrieval_id, event in retrieval_events.items():
        work, artifact = manifest_rights.event_context(
            event,
            snapshots["works"],
            snapshots["artifacts"],
        )
        source_group_ids = manifest_rights.event_source_group_ids(event)
        retrieved_at = datetime.fromisoformat(
            event["retrieved_at"].replace("Z", "+00:00")
        )
        known_at = datetime.fromisoformat(
            event["created_at"].replace("Z", "+00:00")
        )
        operations = ["acquisition"]

        if event.get("response_path") is not None:
            operations.append("storage")

        pending = []

        for operation in operations:
            decision = _decision_header(
                event, subject_type="retrieval", subject_id=retrieval_id, operation=operation,
                created_at=event["created_at"], decision_at=event["retrieved_at"],
            )

            if not active_by_key.get(decision["decision_key"]):
                pending.append(decision)

        if not pending:
            continue

        subjects = manifest_indexes.rights_subjects(work, artifact)
        subjects.update((retrieval_id, event["request_context_id"], *source_group_ids))
        relevant_rights = rights_by_subject.select(subjects)
        applicable = [
            right
            for right in manifest_rights.rights_active_at(relevant_rights, retrieved_at, known_at=known_at)
            if manifest_rights.right_applies_to_event(
                right,
                event,
                work,
                artifact,
                source_group_ids=source_group_ids,
            )
        ]

        for decision in pending:
            controlling = manifest_rights.event_operation_rights(
                applicable,
                operation=decision["operation"],
                event=event,
            )

            if not controlling and event["outcome"] != "recorded":
                continue

            selected_rights = {
                item["rights_record_id"]: item for item in controlling
            }
            condition_fulfilments = fulfilments_by_right.select(set(selected_rights))
            active_fulfilments = [
                item
                for item in manifest_rights.active_condition_fulfilments(
                    condition_fulfilments,
                    at=retrieved_at,
                    known_at=known_at,
                )
                if item["rights_record_id"] in selected_rights
                and manifest_rights.condition_subject_applies_to_event(
                    item,
                    event,
                    work,
                    artifact,
                    source_group_ids=source_group_ids,
                )
            ]
            permitted = bool(controlling) and all(
                manifest_rights.right_permits_event(
                    right,
                    condition_fulfilments,
                    event,
                    work,
                    artifact,
                    at=retrieved_at,
                    known_at=known_at,
                    source_group_ids=source_group_ids,
                )
                for right in controlling
            )

            yield _decision_with_evidence(
                decision, controlling, selected_rights, active_fulfilments,
                permitted=permitted, previous=[],
            )


def _decision_header(
    record: dict[str, Any],
    *,
    subject_type: str,
    subject_id: str,
    operation: str,
    created_at: str,
    decision_at: str,
) -> dict[str, Any]:
    """Связать решение с операцией, её временем и условиями получения файла."""

    context = {
        "acquisition_method": record["acquisition_method"] if operation == "acquisition" else None,
        "acquisition_scope": record["acquisition_scope"] if operation == "acquisition" else None,
    }
    context_sha256 = record_sha256(context)

    return {
        "schema_version": "operation-decisions-v1",
        "created_at": created_at,
        "knowledge_cutoff_at": created_at,
        "decision_key": f"{subject_type}:{subject_id}:{operation}:none:{context_sha256}",
        "operation": operation,
        "derivative_scope": None,
        "subject_type": subject_type,
        "subject_id": subject_id,
        "decision_at": decision_at,
        "context": context,
        "context_sha256": context_sha256,
    }


def _decision_with_evidence(
    decision: dict[str, Any],
    controlling: list[dict[str, Any]],
    selected_rights: dict[str, dict[str, Any]],
    fulfilments: list[dict[str, Any]],
    *,
    permitted: bool,
    previous: list[dict[str, Any]],
) -> dict[str, Any]:
    """Указать статус, определяющие права, выполненные условия и заменённое решение."""

    if not controlling:
        status = "unknown"
    elif permitted:
        status = "allowed"
    elif any(right["status"] == "conditional" for right in controlling):
        status = "conditional_pending"
    else:
        status = "blocked"

    supersedes = None
    if previous:
        latest = max(previous, key=lambda item: (item["decision_at"], item["decision_id"]))
        supersedes = latest["decision_id"]

    return {
        **decision,
        "rights_record_ids": sorted(selected_rights),
        "rights_snapshot_sha256": sha256_bytes(sorted_records_bytes(selected_rights)),
        "condition_fulfilment_ids": sorted(item["fulfilment_id"] for item in fulfilments),
        "supersedes_decision_id": supersedes,
        "status": status,
    }
