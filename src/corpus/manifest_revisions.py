"""Проверка обновлений и формирование ревизий для работ и файлов."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from . import manifest_indexes
from .identity import canonicalize_url, normalize_doi
from .manifest_io import record_sha256
from .manifest_types import (
    HISTORY_REGISTRY_FILES,
    PRIMARY_FIELDS,
    REVISION_ENTITY_FIELD,
    REVISION_KIND_BY_SNAPSHOT,
    SNAPSHOT_REGISTRY_FILES,
    ManifestConflictError,
    ManifestError,
)
from .schema_validation import SchemaCatalog


def records_equivalent(
    kind: str,
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    """Сравнить записи, разрешая повторный импорт снимка с новыми датами."""

    if kind in HISTORY_REGISTRY_FILES:
        return left == right

    ignored = {"created_at", "updated_at"}
    left_semantic = {
        key: value for key, value in left.items() if key not in ignored
    }

    right_semantic = {
        key: value for key, value in right.items() if key not in ignored
    }

    return left_semantic == right_semantic


def merge_update_reasons(
    target: dict[str, str],
    additions: dict[str, str],
    *,
    kind: str,
) -> None:
    """Объединить причины обновлений и отклонить противоречащие значения."""

    for record_id, reason in additions.items():
        normalized_reason = reason.strip()

        if not normalized_reason:
            raise ManifestError(
                f"{kind}: причина обновления {record_id!r} не может быть пустой"
            )

        previous = target.get(record_id)

        if previous is not None and previous != normalized_reason:
            raise ManifestConflictError(
                f"{kind}: для {record_id!r} переданы разные причины обновления"
            )

        target[record_id] = normalized_reason


def validate_snapshot_update(
    kind: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    reason: str | None,
    identity_conflicts: dict[str, dict[str, Any]],
    work_aliases: dict[str, dict[str, Any]],
) -> None:
    """Проверить обязательные инварианты обновляемой текущей записи."""

    record_id = previous[PRIMARY_FIELDS[kind]]

    if not reason or not reason.strip():
        raise ManifestConflictError(
            f"{kind}: обновление {record_id!r} требует непустую причину"
        )

    if previous["created_at"] != current["created_at"]:
        raise ManifestConflictError(
            f"{kind}: created_at записи {record_id!r} неизменяем"
        )

    previous_updated = datetime.fromisoformat(
        previous["updated_at"].replace("Z", "+00:00")
    )

    current_updated = datetime.fromisoformat(
        current["updated_at"].replace("Z", "+00:00")
    )

    if current_updated <= previous_updated:
        raise ManifestConflictError(
            f"{kind}: updated_at записи {record_id!r} должен увеличиваться"
        )

    if kind == "artifacts":
        immutable_fields = ("work_id", "artifact_id", "path", "sha256", "bytes")

        for field in immutable_fields:
            previous_value = previous.get(field)
            current_value = current.get(field)

            # Плановую запись можно материализовать один раз. После
            # появления байтов их идентичность уже не меняется.
            if previous_value is None and current_value is not None:
                continue

            if previous_value != current_value:
                raise ManifestConflictError(
                    f"artifacts: поле {field!r} записи {record_id!r} "
                    "неизменяемо; для других байтов нужен новый артефакт"
                )

    if kind != "works":
        return

    conflict_fields = (
        "doi",
        "edn",
        "title",
        "published_at",
        "journal_id",
        "journal_title",
        "collection_title",
        "source_document_type",
        "canonical_url",
    )

    for field in conflict_fields:
        previous_value = previous.get(field)
        current_value = current.get(field)

        if not previous_value or not current_value or previous_value == current_value:
            continue

        has_resolution = any(
            conflict["work_id"] == record_id
            and conflict["field"] == field
            and conflict["existing_value"] == str(previous_value)
            and conflict["candidate_value"] == str(current_value)
            and conflict["status"] == "resolved_replace_current"
            for conflict in identity_conflicts.values()
        )

        if not has_resolution:
            raise ManifestConflictError(
                f"works: непустое поле {field!r} работы {record_id!r} "
                "можно заменить только после решения конфликта"
            )

    late_alias_fields = {
        "doi": "doi",
        "edn": "edn",
        "canonical_url": "canonical_url",
    }

    for field, alias_type in late_alias_fields.items():
        previous_value = previous.get(field)
        current_value = current.get(field)

        if previous_value is not None or current_value is None:
            continue

        normalized_value = (
            normalize_doi(current_value)
            if field == "doi"
            else canonicalize_url(current_value)
            if field == "canonical_url"
            else current_value
        )
        has_verified_alias = any(
            alias["work_id"] == record_id
            and alias["alias_type"] == alias_type
            and alias["alias_value"] == normalized_value
            for alias in work_aliases.values()
        )

        if not has_verified_alias:
            raise ManifestConflictError(
                f"works: позднее поле {field!r} работы {record_id!r} "
                "требует проверенную запись work_aliases"
            )


def build_revision_records(
    schemas: SchemaCatalog,
    *,
    current: dict[str, dict[str, dict[str, Any]]],
    snapshots: dict[str, dict[str, dict[str, Any]]],
    update_reasons: dict[str, dict[str, str]],
    retrieval_events: dict[str, dict[str, Any]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Построить начальные и обновляющие ревизии текущих записей."""

    result = {
        "work_revisions": {},
        "artifact_revisions": {},
    }
    work_retrieval_ids = manifest_indexes.retrievals_by_work(retrieval_events)

    for kind in SNAPSHOT_REGISTRY_FILES:
        revision_kind = REVISION_KIND_BY_SNAPSHOT[kind]
        entity_field = REVISION_ENTITY_FIELD[kind]
        existing_entity_ids = {
            revision[entity_field]
            for revision in current[revision_kind].values()
        }

        for record_id, record in snapshots[kind].items():
            previous = current[kind].get(record_id)

            if kind == "works":
                source_retrieval_ids = work_retrieval_ids.get(record_id, [])

            else:
                source_retrieval_ids = sorted(
                    retrieval["retrieval_id"]
                    for retrieval in record.get("retrievals", [])
                    if retrieval["retrieval_id"] in retrieval_events
                )

            if record_id not in existing_entity_ids:
                baseline = previous or record
                revision = _make_revision_record(
                    schemas,
                    kind,
                    baseline,
                    previous=None,
                    reason="Первичное создание записи.",
                    source_retrieval_ids=source_retrieval_ids,
                )

                result[revision_kind][
                    revision[PRIMARY_FIELDS[revision_kind]]
                ] = revision

            if previous is None or records_equivalent(kind, previous, record):
                continue

            revision = _make_revision_record(
                schemas,
                kind,
                record,
                previous=previous,
                reason=update_reasons[kind][record_id],
                source_retrieval_ids=source_retrieval_ids,
            )

            result[revision_kind][
                revision[PRIMARY_FIELDS[revision_kind]]
            ] = revision

    return result


def _make_revision_record(
    schemas: SchemaCatalog,
    kind: str,
    record: dict[str, Any],
    *,
    previous: dict[str, Any] | None,
    reason: str,
    source_retrieval_ids: list[str],
) -> dict[str, Any]:
    """Создать детерминированную строку ревизии одного снимка."""

    revision_kind = REVISION_KIND_BY_SNAPSHOT[kind]
    entity_field = REVISION_ENTITY_FIELD[kind]
    entity_id = record[PRIMARY_FIELDS[kind]]
    changed_fields = sorted(
        key
        for key, value in record.items()
        if key not in {"created_at", "updated_at"}
        and (previous is None or previous.get(key) != value)
    )

    payload = {
        "schema_version": f"{revision_kind.replace('_', '-')}-v1",
        entity_field: entity_id,
        "changed_at": (
            record["updated_at"] if previous is not None else record["created_at"]
        ),
        "reason": reason,
        "previous_sha256": (
            record_sha256(previous) if previous is not None else None
        ),
        "new_sha256": record_sha256(record),
        "changed_fields": changed_fields,
        "source_retrieval_ids": source_retrieval_ids,
    }

    digest = record_sha256(payload)
    payload[PRIMARY_FIELDS[revision_kind]] = f"{revision_kind}:{digest}"
    schemas.validate(revision_kind, payload)

    return payload
