"""Проверка связей работ, артефактов, событий получения и решений по правам."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from . import manifest_artifacts, manifest_indexes, manifest_rights
from .manifest_artifacts import (
    local_pdf_text_derivation_error,
    validate_retrieval_projection,
)
from .manifest_identity_validation import (
    validate_identity_conflict_relations,
    validate_work_alias_relations,
    validate_work_identity_uniqueness,
)
from .manifest_io import record_sha256, sha256_bytes, sorted_records_bytes
from .manifest_types import (
    LOCAL_PDF_TEXT_METHODS,
    PRIMARY_FIELDS,
    PROJECT_SUBJECT_ID,
    REVISION_ENTITY_FIELD,
    REVISION_KIND_BY_SNAPSHOT,
    SNAPSHOT_REGISTRY_FILES,
    ManifestError,
)
from .reviewed_extraction_evidence import ReviewedStorageRights


def validate_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    *,
    allow_unresolved_rights: bool = False,
) -> None:
    """Проверить связи работ, артефактов и определяющих записей прав."""

    errors: list[str] = []
    works = records["works"]
    rights = records["rights"]
    artifacts = records["artifacts"]
    manifest_rights.validate_rights_supersedes(rights, errors)

    for right in rights.values():
        if (
            right["scope_type"] == "retrieval"
            and right["scope_id"] not in records["retrieval_events"]
        ):
            errors.append(
                f"rights: {right['rights_record_id']} ссылается на "
                f"отсутствующее событие получения {right['scope_id']!r}"
            )

    reference_time = datetime.now(timezone.utc)
    currently_active = {
        right["rights_record_id"]: right
        for right in manifest_rights.rights_active_at(rights, reference_time, known_at=reference_time)
    }
    active_by_subject = manifest_indexes.HistoricalRecordsBySubject(
        currently_active, "scope_id", "supersedes_rights_record_id",
    )
    fulfilments_by_right = manifest_indexes.HistoricalRecordsBySubject(
        records["condition_fulfilments"], "rights_record_id", "supersedes_fulfilment_id",
    )

    by_artifact_id = {
        record["artifact_id"]: record
        for record in artifacts.values()
        if record.get("artifact_id")
    }

    if len(by_artifact_id) != sum(
        1 for record in artifacts.values() if record.get("artifact_id")
    ):
        errors.append("artifacts: найден повторный artifact_id")

    validate_work_identity_uniqueness(works, errors)

    for artifact in artifacts.values():
        record_id = artifact["artifact_record_id"]
        work = works.get(artifact["work_id"])

        if work is None:
            errors.append(
                f"artifacts: {record_id} ссылается на отсутствующий work_id "
                f"{artifact['work_id']!r}"
            )

            continue

        parent_id = artifact.get("parent_artifact_id")

        if parent_id and parent_id not in by_artifact_id:
            errors.append(
                f"artifacts: {record_id} ссылается на отсутствующего "
                f"родителя {parent_id!r}"
            )

        elif (
            parent_id
            and by_artifact_id[parent_id]["work_id"] != artifact["work_id"]
        ):
            errors.append(
                f"artifacts: {record_id} и его родитель относятся "
                "к разным работам"
            )

        if parent_id in by_artifact_id and (
            by_artifact_id[parent_id]["acquisition_status"] == "recorded"
            and not (
                artifact["representation"] in LOCAL_PDF_TEXT_METHODS
                and artifact.get("extraction_method") in LOCAL_PDF_TEXT_METHODS.values()
            )
        ):
            errors.append(
                f"artifacts: {record_id}: производные от recorded "
                "артефакта запрещены до разрешения использования"
            )

        if (
            parent_id
            and artifact["representation"] in LOCAL_PDF_TEXT_METHODS
            and artifact.get("extraction_method") in LOCAL_PDF_TEXT_METHODS.values()
        ):
            derivation_error = local_pdf_text_derivation_error(
                artifact, by_artifact_id, records["retrieval_events"], rights,
            )

            if derivation_error:
                errors.append(f"artifacts: {record_id}: {derivation_error}")

        if (
            artifact.get("extraction_version") == "legacy-import-v1"
            and artifact.get("content_role") == "full_text"
            and artifact.get("representation") in {"plain_text", "ocr_text"}
        ):
            parent = by_artifact_id.get(parent_id) if parent_id else None
            permitted_methods = {"legacy_pdf", "legacy_pdf_ocr_layout"}

            if (
                parent is None or
                parent.get("representation") != "pdf" or
                artifact.get("extraction_method") not in permitted_methods
            ):
                errors.append(
                    f"artifacts: {record_id}: legacy full_text не имеет "
                    "подтверждённого PDF-происхождения"
                )

        referenced_rights: list[dict[str, Any]] = []

        for rights_id in artifact.get("rights_record_ids", []):
            rights_record = rights.get(rights_id)

            if rights_record is None:
                errors.append(
                    f"artifacts: {record_id} ссылается на отсутствующий "
                    "rights_record_id "
                    f"{rights_id!r}"
                )

            elif not manifest_rights.rights_apply(rights_record, work, artifact):
                errors.append(
                    f"artifacts: право {rights_id!r} не применимо к {record_id}"
                )

            elif (
                rights_record["operation"] == "acquisition"
                and not manifest_rights.right_matches_operation_context(
                    rights_record,
                    artifact,
                    "acquisition",
                )
            ):
                errors.append(
                    f"artifacts: право {rights_id!r} не соответствует "
                    f"режиму {artifact['acquisition_method']}|"
                    f"{artifact['acquisition_scope']} артефакта {record_id}"
                )

            else:
                referenced_rights.append(rights_record)

        for retrieval in artifact.get("retrievals", []):
            retrieval_id = retrieval["retrieval_id"]
            event = records["retrieval_events"].get(retrieval_id)

            if event is None:
                if allow_unresolved_rights and not artifact.get(
                    "rights_record_ids"
                ):
                    continue

                errors.append(
                    f"artifacts: {record_id} ссылается на отсутствующее "
                    f"событие получения {retrieval_id!r}"
                )

                continue

            try:
                validate_retrieval_projection(artifact, retrieval, event)

            except ManifestError as exception:
                errors.append(str(exception))

        if artifact["acquisition_status"] == "recorded":
            _validate_recorded_artifact_origin(
                artifact, work, records["retrieval_events"], errors,
            )
            # Для инвентарного файла основание хранения проверяется по истории решений.
            continue

        if not referenced_rights and allow_unresolved_rights:
            continue

        active_rights = [
            item
            for item in referenced_rights
            if item["rights_record_id"] in currently_active
        ]

        subjects = manifest_indexes.rights_subjects(work, artifact)
        all_active_applicable_rights = [
            item
            for item in active_by_subject.select(subjects).values()
            if manifest_rights.rights_apply(item, work, artifact)
        ]
        fulfilments = fulfilments_by_right.select({item["rights_record_id"] for item in all_active_applicable_rights})

        if artifact["acquisition_status"] == "ready":
            manifest_rights.require_permitting_right(
                active_rights,
                all_active_applicable_rights,
                operation="acquisition",
                artifact=artifact,
                work=work,
                fulfilments=fulfilments,
                artifact_record_id=record_id,
                errors=errors,
            )

        elif artifact["acquisition_status"] == "rights_blocked":
            decisions = manifest_rights.operation_decisions(
                all_active_applicable_rights,
                operation="acquisition",
                artifact=artifact,
            )

            referenced_ids = {
                item["rights_record_id"] for item in active_rights
            }

            if not decisions:
                errors.append(
                    f"artifacts: {record_id} имеет rights_blocked "
                    "без записи acquisition"
                )

            elif not any(
                item["rights_record_id"] in referenced_ids for item in decisions
            ):
                errors.append(
                    f"artifacts: {record_id} не ссылается на определяющую "
                    "запись acquisition"
                )

            elif all(
                manifest_rights.right_permits(
                    item,
                    fulfilments,
                    work,
                    artifact,
                )
                for item in decisions
            ):
                errors.append(
                    f"artifacts: {record_id} имеет rights_blocked, "
                    "но право acquisition "
                    "разрешает операцию"
                )

        if artifact.get("path") is not None:
            manifest_rights.require_permitting_right(
                active_rights,
                all_active_applicable_rights,
                operation="storage",
                artifact=artifact,
                work=work,
                fulfilments=fulfilments,
                artifact_record_id=record_id,
                errors=errors,
            )

    _validate_revision_histories(records, errors)
    _validate_retrieval_event_relations(records, errors)
    validate_work_alias_relations(records, errors)
    validate_identity_conflict_relations(records, errors)
    _validate_condition_fulfilment_relations(records, errors)
    validate_operation_decision_relations(
        records,
        errors,
        require_coverage=not allow_unresolved_rights,
    )

    if errors:
        raise ManifestError("\n".join(errors))


def _validate_recorded_artifact_origin(
    artifact: dict[str, Any],
    work: dict[str, Any],
    retrieval_events: dict[str, dict[str, Any]],
    errors: list[str],
) -> None:
    """Требовать точное инвентарное событие для исходного файла."""

    expected_contexts = {
        "artifact": artifact["artifact_record_id"],
        "work": artifact["work_id"],
        "source": work["source_id"],
    }

    for retrieval in artifact["retrievals"]:
        event = retrieval_events.get(retrieval["retrieval_id"])

        if event is None or event["outcome"] != "recorded":
            continue

        if (
            event["response_path"] == artifact["path"]
            and event["response_sha256"] == artifact["sha256"]
            and event["response_bytes"] == artifact["bytes"]
            and event["acquisition_method"] == artifact["acquisition_method"]
            and event["acquisition_scope"] == artifact["acquisition_scope"]
            and event["request_context_id"]
            == expected_contexts[event["request_context_type"]]
        ):
            return

    errors.append(
        f"artifacts: {artifact['artifact_record_id']}: recorded требует "
        "события с теми же байтами, контекстом и режимом получения"
    )


def _validate_revision_histories(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
) -> None:
    """Проверить цепочки ревизий и их соответствие текущим снимкам."""

    retrieval_ids = set(records["retrieval_events"])

    for kind in SNAPSHOT_REGISTRY_FILES:
        revision_kind = REVISION_KIND_BY_SNAPSHOT[kind]
        entity_field = REVISION_ENTITY_FIELD[kind]
        by_entity: dict[str, list[dict[str, Any]]] = {}

        for revision in records[revision_kind].values():
            entity_id = revision[entity_field]
            by_entity.setdefault(entity_id, []).append(revision)

            if entity_id not in records[kind]:
                errors.append(
                    f"{revision_kind}: ревизия ссылается на отсутствующий "
                    f"{entity_field}={entity_id!r}"
                )

            for retrieval_id in revision["source_retrieval_ids"]:
                if retrieval_id not in retrieval_ids:
                    errors.append(
                        f"{revision_kind}: неизвестный source_retrieval_id "
                        f"{retrieval_id!r}"
                    )

        for entity_id, revisions in by_entity.items():
            ordered = sorted(
                revisions,
                key=lambda item: (
                    datetime.fromisoformat(
                        item["changed_at"].replace("Z", "+00:00")
                    ),
                    item[PRIMARY_FIELDS[revision_kind]],
                ),
            )

            if ordered[0]["previous_sha256"] is not None:
                errors.append(
                    f"{revision_kind}: первая ревизия {entity_id!r} "
                    "должна иметь previous_sha256=null"
                )

            previous_sha256: str | None = None

            for index, revision in enumerate(ordered):
                if index and revision["previous_sha256"] != previous_sha256:
                    errors.append(
                        f"{revision_kind}: разрыв цепочки ревизий {entity_id!r}"
                    )

                previous_sha256 = revision["new_sha256"]

            current_record = records[kind].get(entity_id)

            if (
                current_record is not None
                and previous_sha256 != record_sha256(current_record)
            ):
                errors.append(
                    f"{revision_kind}: последняя ревизия {entity_id!r} "
                    "не соответствует текущему снимку"
                )

        for entity_id in records[kind]:
            if entity_id not in by_entity:
                errors.append(
                    f"{revision_kind}: для {entity_id!r} отсутствует "
                    "начальная ревизия"
                )


def _validate_retrieval_event_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
) -> None:
    """Проверить контексты, права и материализацию событий получения."""

    works = records["works"]
    artifacts = records["artifacts"]
    rights = records["rights"]
    fulfilments = records["condition_fulfilments"]
    rights_by_subject = manifest_indexes.HistoricalRecordsBySubject(rights, "scope_id", "supersedes_rights_record_id")
    fulfilments_by_right = manifest_indexes.HistoricalRecordsBySubject(
        fulfilments, "rights_record_id", "supersedes_fulfilment_id",
    )

    superseded_decisions = {
        item["supersedes_decision_id"]
        for item in records["operation_decisions"].values()
        if item.get("supersedes_decision_id")
    }
    event_decisions = {
        (item["subject_id"], item["operation"]): item
        for item in records["operation_decisions"].values()
        if item["subject_type"] == "retrieval"
        and item["decision_id"] not in superseded_decisions
    }

    for event in records["retrieval_events"].values():
        retrieval_id = event["retrieval_id"]
        context_type = event["request_context_type"]
        context_id = event["request_context_id"]
        context_artifact = artifacts.get(context_id)
        event_created_at = datetime.fromisoformat(
            event["created_at"].replace("Z", "+00:00")
        )
        retrieved_at = datetime.fromisoformat(
            event["retrieved_at"].replace("Z", "+00:00")
        )

        if retrieved_at > event_created_at:
            errors.append(
                f"retrieval_events: {retrieval_id}: retrieved_at позже "
                "created_at записи"
            )

        if event_created_at > datetime.now(timezone.utc):
            errors.append(
                f"retrieval_events: {retrieval_id}: created_at в будущем"
            )

        if context_type == "work" and context_id not in works:
            errors.append(
                f"retrieval_events: {retrieval_id} ссылается на "
                f"отсутствующую работу {context_id!r}"
            )

        elif context_type == "artifact" and context_id not in artifacts:
            errors.append(
                f"retrieval_events: {retrieval_id} ссылается на "
                f"отсутствующий артефакт {context_id!r}"
            )

        elif context_type == "artifact" and context_artifact is not None and not any(
            item["retrieval_id"] == retrieval_id
            for item in context_artifact.get("retrievals", [])
        ):
            errors.append(
                f"retrieval_events: {retrieval_id} не материализован "
                f"в retrievals артефакта {context_id!r}"
            )

        work, artifact = manifest_rights.event_context(event, works, artifacts)
        source_group_ids = manifest_rights.event_source_group_ids(event)
        subjects = manifest_indexes.rights_subjects(work, artifact)
        subjects.update((retrieval_id, context_id, *source_group_ids))
        event_rights = rights_by_subject.select(subjects)
        event_fulfilments = fulfilments_by_right.select(set(event_rights))
        _validate_event_source_group(event, works, errors)
        referenced_rights: list[dict[str, Any]] = []

        for rights_id in event["rights_record_ids"]:
            right = rights.get(rights_id)

            if right is None:
                errors.append(
                    f"retrieval_events: {retrieval_id} ссылается на "
                    f"неизвестное право {rights_id!r}"
                )

            elif not manifest_rights.right_applies_to_event(
                right,
                event,
                work,
                artifact,
                source_group_ids=source_group_ids,
            ):
                errors.append(
                    f"retrieval_events: право {rights_id!r} не применимо "
                    f"к событию {retrieval_id!r}"
                )

            elif right["operation"] == "acquisition" and (
                right["acquisition_method"] != event["acquisition_method"]
                or right["acquisition_scope"] != event["acquisition_scope"]
            ):
                errors.append(
                    f"retrieval_events: право {rights_id!r} не соответствует "
                    f"режиму события {retrieval_id!r}"
                )

            else:
                referenced_rights.append(right)

        required_operations = ["acquisition"]

        if event.get("response_path") is not None:
            required_operations.append("storage")

        for operation in required_operations:
            # Исторический факт проверяем тем набором сведений, который
            # был зафиксирован решением, а не всем известным сегодня.
            decision = event_decisions.get((retrieval_id, operation), {})
            cutoff = decision.get("knowledge_cutoff_at")
            known_at = datetime.fromisoformat(cutoff.replace("Z", "+00:00")) if cutoff else None
            rights_at_event = manifest_rights.rights_active_at(event_rights, retrieved_at, known_at=known_at)
            all_active_applicable_rights = [
                right
                for right in rights_at_event
                if manifest_rights.right_applies_to_event(
                    right, event, work, artifact, source_group_ids=source_group_ids
                )
            ]
            referenced_ids = {
                right["rights_record_id"]
                for right in referenced_rights
                if right in rights_at_event
            }
            controlling = manifest_rights.event_operation_rights(
                all_active_applicable_rights,
                operation=operation,
                event=event,
            )

            if not controlling:
                if event["outcome"] != "recorded":
                    errors.append(
                        f"retrieval_events: {retrieval_id} не имеет "
                        f"применимой записи {operation}"
                    )
                continue

            controlling_ids = {
                right["rights_record_id"] for right in controlling
            }

            if not controlling_ids.issubset(referenced_ids):
                errors.append(
                    f"retrieval_events: {retrieval_id} не ссылается "
                    f"на определяющие права {operation}"
                )

            factual_operation = (
                event["outcome"] != "recorded"
                and (operation == "storage" or event["outcome"] != "failed")
            )

            if factual_operation and not all(
                manifest_rights.right_permits_event(
                    right,
                    event_fulfilments,
                    event,
                    work,
                    artifact,
                    at=retrieved_at,
                    known_at=known_at,
                    source_group_ids=source_group_ids,
                )
                for right in controlling
            ):
                errors.append(
                    f"retrieval_events: {retrieval_id}: операция "
                    f"{operation} не разрешена"
                )

        if event.get("response_path") is not None and event["outcome"] != "recorded":
            _validate_current_retrieval_storage(
                event,
                work,
                artifact,
                event_rights,
                event_fulfilments,
                errors,
                source_group_ids=source_group_ids,
            )


def _validate_current_retrieval_storage(
    event: dict[str, Any],
    work: dict[str, Any] | None,
    artifact: dict[str, Any] | None,
    rights: dict[str, dict[str, Any]],
    fulfilments: dict[str, dict[str, Any]],
    errors: list[str],
    *,
    source_group_ids: set[str],
) -> None:
    """Проверить текущее право хранить сохранённый HTTP-ответ."""

    reference_time = datetime.now(timezone.utc)
    applicable = [
        right
        for right in manifest_rights.rights_active_at(rights, reference_time, known_at=reference_time)
        if manifest_rights.right_applies_to_event(
            right,
            event,
            work,
            artifact,
            source_group_ids=source_group_ids,
        )
    ]
    controlling = manifest_rights.event_operation_rights(
        applicable,
        operation="storage",
        event=event,
    )
    retrieval_id = event["retrieval_id"]

    if not controlling:
        errors.append(
            f"retrieval_events: {retrieval_id} не имеет текущего "
            "права на хранение ответа"
        )
        return

    if not all(
        manifest_rights.right_permits_event(
            right,
            fulfilments,
            event,
            work,
            artifact,
            at=reference_time,
            source_group_ids=source_group_ids,
        )
        for right in controlling
    ):
        errors.append(
            f"retrieval_events: текущее хранение ответа {retrieval_id!r} "
            "не разрешено"
        )


def _validate_event_source_group(
    event: dict[str, Any],
    works: dict[str, dict[str, Any]],
    errors: list[str],
) -> None:
    """Сверить группу события с известными карточками того же источника."""

    if event["request_context_type"] != "source":
        return

    source_id = event["request_context_id"]
    known_groups = {
        work["source_group_id"]
        for work in works.values()
        if work["source_id"] == source_id
    }

    if not known_groups:
        return

    source_group_id = event["source_group_id"]

    if known_groups != {source_group_id}:
        errors.append(
            f"retrieval_events: группа {source_group_id!r} источника "
            f"{source_id!r} не совпадает с карточками работ"
        )


def _validate_condition_fulfilment_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
) -> None:
    """Проверить точные условия, субъекты и цепочки их выполнения."""

    rights = records["rights"]
    works = records["works"]
    artifacts = records["artifacts"]
    retrievals = records["retrieval_events"]
    successors: dict[str, str] = {}
    graph: dict[str, str] = {}
    now = datetime.now(timezone.utc)

    for fulfilment in records["condition_fulfilments"].values():
        fulfilment_id = fulfilment["fulfilment_id"]
        right = rights.get(fulfilment["rights_record_id"])
        satisfied_at = datetime.fromisoformat(
            fulfilment["satisfied_at"].replace("Z", "+00:00")
        )
        recorded_at = datetime.fromisoformat(
            fulfilment["created_at"].replace("Z", "+00:00")
        )

        if recorded_at > now or satisfied_at > recorded_at:
            errors.append(
                f"condition_fulfilments: {fulfilment_id}: дата записи "
                "должна быть не раньше выполнения условия и не в будущем"
            )

        if satisfied_at > now:
            errors.append(
                f"condition_fulfilments: {fulfilment_id} имеет "
                "satisfied_at в будущем"
            )

        if right is None:
            errors.append(
                f"condition_fulfilments: {fulfilment_id} ссылается на "
                "неизвестную запись прав"
            )

        elif fulfilment["condition"] not in right["rights_conditions"]:
            errors.append(
                f"condition_fulfilments: условие {fulfilment_id} "
                "отсутствует в записи прав"
            )

        subject_type = fulfilment["subject_type"]
        subject_id = fulfilment["subject_id"]

        if subject_type == "work" and subject_id not in works:
            errors.append(
                f"condition_fulfilments: неизвестная работа {subject_id!r}"
            )

        elif subject_type == "artifact" and subject_id not in artifacts:
            errors.append(
                f"condition_fulfilments: неизвестный артефакт {subject_id!r}"
            )

        elif subject_type == "retrieval" and subject_id not in retrievals:
            errors.append(
                f"condition_fulfilments: неизвестное получение {subject_id!r}"
            )

        previous_id = fulfilment.get("supersedes_fulfilment_id")

        if not previous_id:
            continue

        previous = records["condition_fulfilments"].get(previous_id)

        if previous is None:
            errors.append(
                f"condition_fulfilments: {fulfilment_id} заменяет "
                f"неизвестную запись {previous_id!r}"
            )
            continue

        comparable = ("rights_record_id", "condition", "subject_type", "subject_id")

        if any(fulfilment[field] != previous[field] for field in comparable):
            errors.append(
                f"condition_fulfilments: {fulfilment_id} заменяет "
                "выполнение другого условия или субъекта"
            )

        created_at = datetime.fromisoformat(
            fulfilment["created_at"].replace("Z", "+00:00")
        )
        previous_created_at = datetime.fromisoformat(
            previous["created_at"].replace("Z", "+00:00")
        )

        if created_at <= previous_created_at:
            errors.append(
                f"condition_fulfilments: {fulfilment_id} должен быть "
                "создан позже заменяемой записи"
            )

        if previous_id in successors:
            errors.append(
                f"condition_fulfilments: {previous_id!r} имеет два преемника"
            )

        successors[previous_id] = fulfilment_id
        graph[fulfilment_id] = previous_id

    for start in graph:
        seen: set[str] = set()
        current: str | None = start

        while current in graph:
            if current in seen:
                errors.append(
                    f"condition_fulfilments: цикл supersedes около {current!r}"
                )
                break

            seen.add(current)
            current = graph[current]


def _validate_reviewed_storage_decisions(
    records: dict[str, dict[str, dict[str, Any]]],
    active: dict[tuple[str, str, str], list[dict[str, Any]]],
    errors: list[str],
) -> None:
    """Проверить отдельное решение о хранении PDF и исторический момент извлечения."""

    parent_rights = {
        right["scope_id"]: right["rights_record_id"] for right in records["rights"].values()
        if right["rights_record_id"].startswith("right:reviewed-pdf:")
    }

    if not parent_rights:
        return

    decisions = records["operation_decisions"]
    history: dict[str, list[dict[str, Any]]] = {}
    permissions = ReviewedStorageRights(records["rights"], records["condition_fulfilments"])

    for decision in decisions.values():
        if decision["status"] == "allowed" and decision["operation"] == "storage":
            for right_id in decision["rights_record_ids"]:
                if not right_id.startswith(("right:reviewed-pdf:", "right:reviewed-text:")):
                    continue

                right = records["rights"].get(right_id)
                if right is None:
                    continue

                checked = {
                    item["condition"] for key in decision["condition_fulfilment_ids"]
                    if (item := records["condition_fulfilments"].get(key)) is not None
                    and item["subject_type"] == "artifact" and item["subject_id"] == right["scope_id"]
                    and item["rights_record_id"] == right_id and item["evidence_sha256"] == right["rights_evidence_sha256"]
                }
                if checked != set(right["rights_conditions"]):
                    errors.append(f"DEC-025: условия хранения {right_id} не подтверждены свидетельством этого файла")

        if (
            decision["subject_type"] == "artifact" and decision["subject_id"] in parent_rights
            and decision["operation"] == "storage"
        ):
            history.setdefault(decision["subject_id"], []).append(decision)

    for parent_id, right_id in parent_rights.items():
        previous_operations = [("artifact", parent_id, "acquisition")]
        parent = records["artifacts"].get(parent_id, {})

        for event in parent.get("retrievals", []):
            previous_operations.extend(
                ("retrieval", event["retrieval_id"], operation) for operation in ("acquisition", "storage")
            )

        for key in previous_operations:
            current = active.get(key, [])
            if len(current) != 1 or current[0]["status"] != "unknown" or current[0]["supersedes_decision_id"]:
                errors.append(f"DEC-025: исходное решение {key[2]} для {key[1]} должно остаться unknown")

        # Начало разрешённого хранения требует новой записи с моментом фактической проверки.
        storage = [item for item in history.get(parent_id, []) if right_id in item["rights_record_ids"]]
        reviewed_at = datetime.fromisoformat(records["rights"][right_id]["created_at"])
        work = records["works"].get(parent.get("work_id", ""))

        if work is None or not permissions.permits(parent, work, right_id, reviewed_at) or not any(
            item["status"] == "allowed" and decisions.get(item["supersedes_decision_id"], {}).get("status") == "unknown"
            and datetime.fromisoformat(item["decision_at"]) == reviewed_at
            for item in storage
        ):
            errors.append(f"DEC-025: отсутствует новое разрешающее решение хранения PDF {parent_id}")

    for child in records["artifacts"].values():
        child_rights = child["rights_record_ids"]
        if not any(item.startswith("right:reviewed-text:") for item in child_rights):
            continue

        parent_id = f"artifact-record:{child['parent_artifact_id']}"
        at = datetime.fromisoformat(child["created_at"])
        known = [
            item for item in history.get(parent_id, [])
            if datetime.fromisoformat(item["decision_at"]) <= at and datetime.fromisoformat(item["created_at"]) <= at
        ]
        previous_ids = {item["supersedes_decision_id"] for item in known}
        controlling = [item for item in known if item["decision_id"] not in previous_ids]
        source_pdf = records["artifacts"].get(parent_id)
        work = records["works"].get(child["work_id"])
        parent_right = records["rights"].get(parent_rights.get(parent_id, ""))

        if (
            len(controlling) != 1 or controlling[0]["status"] != "allowed"
            or parent_rights.get(parent_id) not in controlling[0]["rights_record_ids"]
            or source_pdf is None or work is None or parent_right is None
            or not permissions.permits(source_pdf, work, parent_right["rights_record_id"], at)
        ):
            errors.append(f"DEC-025: у TXT {child['artifact_record_id']} нет действовавшего решения хранения PDF")


def validate_operation_decision_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
    *,
    require_coverage: bool,
) -> None:
    """Проверить основания и цепочки исторических решений по операциям."""

    rights = records["rights"]
    fulfilments = records["condition_fulfilments"]
    decisions = records["operation_decisions"]
    successors: dict[str, str] = {}
    graph: dict[str, str] = {}
    rights_by_subject = manifest_indexes.HistoricalRecordsBySubject(rights, "scope_id", "supersedes_rights_record_id")
    fulfilments_by_right = manifest_indexes.HistoricalRecordsBySubject(
        fulfilments, "rights_record_id", "supersedes_fulfilment_id",
    )

    for decision_id, decision in decisions.items():
        actual_context_sha256 = record_sha256(decision["context"])

        if decision["context_sha256"] != actual_context_sha256:
            errors.append(
                f"operation_decisions: context_sha256 решения "
                f"{decision_id!r} не совпадает"
            )

        for rights_id in decision["rights_record_ids"]:
            if rights_id not in rights:
                errors.append(
                    f"operation_decisions: {decision_id} ссылается на "
                    f"неизвестное право {rights_id!r}"
                )

        selected_rights = {
            rights_id: rights[rights_id]
            for rights_id in decision["rights_record_ids"]
            if rights_id in rights
        }

        if decision["rights_snapshot_sha256"] != sha256_bytes(
            sorted_records_bytes(selected_rights)
        ):
            errors.append(
                f"operation_decisions: rights_snapshot_sha256 решения "
                f"{decision_id!r} не совпадает"
            )

        _validate_operation_decision_semantics(
            decision,
            records,
            selected_rights,
            errors,
            rights_by_subject,
            fulfilments_by_right,
        )

        for fulfilment_id in decision["condition_fulfilment_ids"]:
            if fulfilment_id not in fulfilments:
                errors.append(
                    f"operation_decisions: {decision_id} ссылается на "
                    f"неизвестное выполнение условия {fulfilment_id!r}"
                )

        previous_id = decision.get("supersedes_decision_id")

        if not previous_id:
            continue

        previous = decisions.get(previous_id)

        if previous is None:
            errors.append(
                f"operation_decisions: {decision_id} заменяет "
                f"неизвестное решение {previous_id!r}"
            )
            continue

        comparable = (
            "decision_key",
            "operation",
            "derivative_scope",
            "subject_type",
            "subject_id",
        )

        if any(decision[field] != previous[field] for field in comparable):
            errors.append(
                f"operation_decisions: {decision_id} заменяет решение "
                "с другим ключом, субъектом или типом производного объекта"
            )

        decision_at = datetime.fromisoformat(
            decision["decision_at"].replace("Z", "+00:00")
        )
        previous_decision_at = datetime.fromisoformat(
            previous["decision_at"].replace("Z", "+00:00")
        )

        if decision_at <= previous_decision_at:
            errors.append(
                f"operation_decisions: {decision_id} должно быть принято "
                "позже заменяемого решения"
            )

        if previous_id in successors:
            errors.append(
                f"operation_decisions: {previous_id!r} имеет два преемника"
            )

        successors[previous_id] = decision_id
        graph[decision_id] = previous_id

    for start in graph:
        seen: set[str] = set()
        current: str | None = start

        while current in graph:
            if current in seen:
                errors.append(
                    f"operation_decisions: цикл supersedes около {current!r}"
                )
                break

            seen.add(current)
            current = graph[current]

    superseded_decision_ids = set(successors)
    active_by_key: dict[str, str] = {}

    for decision_id, decision in decisions.items():
        if decision_id in superseded_decision_ids:
            continue

        previous_id = active_by_key.get(decision["decision_key"])

        if previous_id is not None:
            errors.append(
                f"operation_decisions: ключ {decision['decision_key']!r} "
                f"имеет два активных решения: {previous_id!r} и {decision_id!r}"
            )

        active_by_key[decision["decision_key"]] = decision_id

    decisions_by_subject = manifest_indexes.active_decisions_by_subject(decisions, superseded_decision_ids)
    _validate_reviewed_storage_decisions(records, decisions_by_subject, errors)

    if not require_coverage:
        return

    artifacts_by_id = {
        item["artifact_id"]: item for item in records["artifacts"].values()
        if item.get("artifact_id")
    }

    for artifact_id, artifact in records["artifacts"].items():
        operations: list[str] = []

        if (
            artifact["acquisition_status"] in {"rights_blocked", "ready", "retrieved", "recorded"}
            and not manifest_artifacts.is_local_pdf_text_derivative(
                artifact, artifacts_by_id, records["retrieval_events"], rights,
            )
        ):
            operations.append("acquisition")

        if artifact.get("path") is not None:
            operations.append("storage")

        for operation in operations:
            matching_decisions = decisions_by_subject.get(("artifact", artifact_id, operation), [])

            if not matching_decisions:
                errors.append(
                    f"operation_decisions: для артефакта {artifact_id!r} "
                    f"нет активного решения {operation}"
                )

            elif (
                operation == "acquisition"
                and artifact["acquisition_status"] == "retrieved"
                and not any(
                    item["status"] == "allowed"
                    for item in matching_decisions
                )
            ):
                errors.append(
                    f"operation_decisions: получение артефакта "
                    f"{artifact_id!r} не имеет разрешающего решения"
                )

    for retrieval_id, event in records["retrieval_events"].items():
        operations = ["acquisition"]

        if event.get("response_path") is not None:
            operations.append("storage")

        for operation in operations:
            if ("retrieval", retrieval_id, operation) not in decisions_by_subject:
                errors.append(
                    f"operation_decisions: для получения {retrieval_id!r} "
                    f"нет активного решения {operation}"
                )


def _validate_operation_decision_semantics(
    decision: dict[str, Any],
    records: dict[str, dict[str, dict[str, Any]]],
    selected_rights: dict[str, dict[str, Any]],
    errors: list[str],
    rights_by_subject: manifest_indexes.HistoricalRecordsBySubject,
    fulfilments_by_right: manifest_indexes.HistoricalRecordsBySubject,
) -> None:
    """Сверить историческое решение с субъектом, правами и условиями."""

    decision_id = decision["decision_id"]
    subject_type = decision["subject_type"]
    subject_id = decision["subject_id"]
    decision_at = datetime.fromisoformat(
        decision["decision_at"].replace("Z", "+00:00")
    )
    created_at = datetime.fromisoformat(
        decision["created_at"].replace("Z", "+00:00")
    )
    cutoff = decision.get("knowledge_cutoff_at")
    known_at = datetime.fromisoformat(cutoff.replace("Z", "+00:00")) if cutoff else None
    operation = decision["operation"]
    inventory_operation = False

    if known_at is not None and (known_at != created_at or known_at < decision_at):
        errors.append(
            f"operation_decisions: {decision_id}: knowledge_cutoff_at должен "
            "совпадать с created_at и быть не раньше операции"
        )

    if decision_at > created_at:
        errors.append(
            f"operation_decisions: {decision_id}: decision_at позже created_at"
        )

    if created_at > datetime.now(timezone.utc):
        errors.append(
            f"operation_decisions: {decision_id}: created_at в будущем"
        )

    if subject_type == "project" and subject_id != PROJECT_SUBJECT_ID:
        errors.append(
            f"operation_decisions: {decision_id} относится к чужому проекту"
        )
        return

    if subject_type == "work" and subject_id not in records["works"]:
        errors.append(
            f"operation_decisions: {decision_id} ссылается на "
            f"неизвестную работу {subject_id!r}"
        )
        return

    if subject_type == "artifact":
        artifact = records["artifacts"].get(subject_id)

        if artifact is None:
            errors.append(
                f"operation_decisions: {decision_id} ссылается на "
                f"неизвестный артефакт {subject_id!r}"
            )
            return

        work = records["works"].get(artifact["work_id"])

        if work is None:
            return

        inventory_operation = (
            artifact["acquisition_status"] == "recorded"
            and operation in {"acquisition", "storage"}
        )

        expected_context = {
            "acquisition_method": (
                artifact["acquisition_method"]
                if operation == "acquisition"
                else None
            ),
            "acquisition_scope": (
                artifact["acquisition_scope"]
                if operation == "acquisition"
                else None
            ),
        }
        historical_rights = rights_by_subject.select(manifest_indexes.rights_subjects(work, artifact))
        applicable = [
            right
            for right in manifest_rights.rights_active_at(historical_rights, decision_at, known_at=known_at)
            if manifest_rights.rights_apply(right, work, artifact)
            and (
                operation != "derivatives_release"
                or decision["derivative_scope"] in right["derivative_scope"]
            )
        ]
        controlling = manifest_rights.operation_decisions(
            applicable,
            operation=operation,
            artifact=artifact,
        )

        if inventory_operation and not {
            right["rights_record_id"] for right in controlling
        }.issubset(artifact["rights_record_ids"]):
            errors.append(
                f"operation_decisions: {decision_id}: recorded артефакт "
                f"не ссылается на определяющие права {operation}"
            )

        def artifact_permits(right: dict[str, Any]) -> bool:
            """Проверить право решения для выбранного артефакта."""

            return manifest_rights.right_permits_at(
                right,
                historical_fulfilments,
                work,
                artifact,
                at=decision_at,
                known_at=known_at,
            )

        def artifact_subject_applies(item: dict[str, Any]) -> bool:
            """Проверить выполнение условия для выбранного артефакта."""

            return manifest_rights.condition_subject_applies(item, work, artifact)

        permits = artifact_permits
        subject_applies = artifact_subject_applies

    elif subject_type == "retrieval":
        event = records["retrieval_events"].get(subject_id)

        if event is None:
            errors.append(
                f"operation_decisions: {decision_id} ссылается на "
                f"неизвестное получение {subject_id!r}"
            )
            return

        inventory_operation = (
            event["outcome"] == "recorded"
            and operation in {"acquisition", "storage"}
        )

        if operation == "storage" and event.get("response_path") is None:
            errors.append(
                f"operation_decisions: {decision_id} фиксирует storage "
                "без сохранённого ответа"
            )

        if known_at is not None and operation in {"acquisition", "storage"}:
            retrieved_at = datetime.fromisoformat(event["retrieved_at"].replace("Z", "+00:00"))

            if decision_at != retrieved_at:
                errors.append(
                    f"operation_decisions: {decision_id}: момент операции "
                    "не совпадает с фактическим HTTP-получением"
                )

        event_work, event_artifact = manifest_rights.event_context(
            event,
            records["works"],
            records["artifacts"],
        )
        source_group_ids = manifest_rights.event_source_group_ids(
            event,
        )
        expected_context = {
            "acquisition_method": (
                event["acquisition_method"]
                if operation == "acquisition"
                else None
            ),
            "acquisition_scope": (
                event["acquisition_scope"]
                if operation == "acquisition"
                else None
            ),
        }
        subjects = manifest_indexes.rights_subjects(event_work, event_artifact)
        subjects.update((subject_id, event["request_context_id"], *source_group_ids))
        historical_rights = rights_by_subject.select(subjects)
        applicable = [
            right
            for right in manifest_rights.rights_active_at(historical_rights, decision_at, known_at=known_at)
            if manifest_rights.right_applies_to_event(
                right,
                event,
                event_work,
                event_artifact,
                source_group_ids=source_group_ids,
            )
            and (
                operation != "derivatives_release"
                or decision["derivative_scope"] in right["derivative_scope"]
            )
        ]
        controlling = manifest_rights.event_operation_rights(
            applicable,
            operation=operation,
            event=event,
        )

        def retrieval_permits(right: dict[str, Any]) -> bool:
            """Проверить право решения для выбранного получения."""

            return manifest_rights.right_permits_event(
                right,
                historical_fulfilments,
                event,
                event_work,
                event_artifact,
                at=decision_at,
                known_at=known_at,
                source_group_ids=source_group_ids,
            )

        def retrieval_subject_applies(item: dict[str, Any]) -> bool:
            """Проверить выполнение условия для выбранного получения."""

            return manifest_rights.condition_subject_applies_to_event(
                item,
                event,
                event_work,
                event_artifact,
                source_group_ids=source_group_ids,
            )

        permits = retrieval_permits
        subject_applies = retrieval_subject_applies

    else:
        # Для решений уровня проекта, источника и работы в текущих схемах
        # нет полного контекста артефакта. Их хеши и ссылки всё равно
        # проверяются, а строгая семантика применяется к фактам хранения.
        return

    if decision["context"] != expected_context:
        errors.append(
            f"operation_decisions: контекст решения {decision_id!r} "
            "не соответствует субъекту"
        )

    controlling_ids = {
        right["rights_record_id"] for right in controlling
    }
    historical_fulfilments = fulfilments_by_right.select(controlling_ids)

    if not controlling_ids and not inventory_operation:
        errors.append(
            f"operation_decisions: {decision_id} не имеет определяющих прав"
        )

    if set(selected_rights) != controlling_ids:
        errors.append(
            f"operation_decisions: {decision_id} содержит не тот набор "
            "определяющих прав"
        )

    permitted = bool(controlling) and all(permits(right) for right in controlling)

    if not controlling and inventory_operation:
        expected_status = "unknown"

    elif permitted:
        expected_status = "allowed"

    elif any(right["status"] == "conditional" for right in controlling):
        expected_status = "conditional_pending"

    else:
        expected_status = "blocked"

    if decision["status"] != expected_status:
        errors.append(
            f"operation_decisions: статус решения {decision_id!r} "
            f"должен быть {expected_status!r}"
        )

    expected_fulfilment_ids: set[str] = set()

    if controlling_ids:
        active_fulfilments = manifest_rights.active_condition_fulfilments(
            historical_fulfilments,
            at=decision_at,
            known_at=known_at,
        )
        expected_fulfilment_ids = {
            item["fulfilment_id"]
            for item in active_fulfilments
            if item["rights_record_id"] in controlling_ids
            and subject_applies(item)
        }

    if set(decision["condition_fulfilment_ids"]) != expected_fulfilment_ids:
        errors.append(
            f"operation_decisions: выполнения условий решения "
            f"{decision_id!r} не соответствуют журналу"
        )
