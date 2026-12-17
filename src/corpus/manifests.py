"""Пакетная запись, проверка и фиксация реестров корпуса."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from . import manifest_relations, manifest_rights
from .manifest_artifacts import (
    BlobSpec,
    is_local_pdf_text_derivative,
    remove_new_blobs,
    resolve_data_path,
    validate_artifact_payloads,
    validate_parent_cycles,
    validate_retrieval_projection,
    write_blobs,
)
from .manifest_decisions import build_operation_decisions
from .manifest_freeze import frozen_directory, verify_frozen_version, write_frozen_version
from .manifest_io import (
    DuplicateJsonKeyError,
    canonical_json as canonical_json,
    object_without_duplicate_keys,
    records_bytes,
    replace_file_bytes,
    sha256_bytes as sha256_bytes,
    sha256_file as sha256_file,
    sorted_records_bytes,
)
from .manifest_revisions import (
    build_revision_records,
    merge_update_reasons,
    records_equivalent,
    validate_snapshot_update,
)
from .manifest_types import (
    FREEZE_VERSION_PATTERN as FREEZE_VERSION_PATTERN,
    HISTORY_REGISTRY_FILES,
    LOCAL_PDF_TEXT_METHODS as LOCAL_PDF_TEXT_METHODS,
    PLAN_HISTORY_FIELDS,
    PRIMARY_FIELDS,
    PROJECT_SUBJECT_ID,
    REGISTRY_FILES,
    REVISION_ENTITY_FIELD as REVISION_ENTITY_FIELD,
    REVISION_KIND_BY_SNAPSHOT as REVISION_KIND_BY_SNAPSHOT,
    SCOPE_SPECIFICITY as SCOPE_SPECIFICITY,
    SNAPSHOT_REGISTRY_FILES,
    AuditReport,
    CommitResult,
    FreezeResult,
    FrozenReport,
    ManifestConcurrencyError,
    ManifestConflictError,
    ManifestError,
    ManifestPlan,
    PlannedBlob as PlannedBlob,
)
from .schema_validation import SchemaCatalog, SchemaValidationError

CurrentSnapshot = dict[str, dict[str, dict[str, Any]]]

_BlobSpec = BlobSpec


@dataclass
class _AnalyzedCommit:
    """Полностью проверенное состояние, готовое к записи."""

    snapshots: dict[str, dict[str, dict[str, Any]]]
    history_additions: dict[str, list[dict[str, Any]]]
    inserted: dict[str, int]
    updated: dict[str, int]
    unchanged: dict[str, int]
    blob_state: dict[str, int]


def _snapshot_bytes(
    kind: str,
    records: dict[str, dict[str, Any]],
) -> bytes:
    """Сериализовать полный снимок в устойчивом порядке первичных ключей."""

    if kind not in SNAPSHOT_REGISTRY_FILES:
        raise KeyError(f"Реестр {kind!r} не является текущим снимком")

    return sorted_records_bytes(records)


class ManifestStore:
    """Хранилище текущих снимков и неизменяемой истории корпуса."""

    # Эти имена используются регистраторами пакетов и производных текстов.
    _validate_operation_decision_relations = staticmethod(manifest_relations.validate_operation_decision_relations)
    _is_local_pdf_text_derivative = staticmethod(is_local_pdf_text_derivative)
    _active_condition_fulfilments = staticmethod(manifest_rights.active_condition_fulfilments)
    _event_context = staticmethod(manifest_rights.event_context)
    _right_applies_to_event = staticmethod(manifest_rights.right_applies_to_event)
    _event_source_group_ids = staticmethod(manifest_rights.event_source_group_ids)
    _right_is_known_and_effective = staticmethod(manifest_rights.right_is_known_and_effective)
    _rights_active_at = staticmethod(manifest_rights.rights_active_at)
    _right_permits_at = staticmethod(manifest_rights.right_permits_at)
    _right_matches_operation_context = staticmethod(manifest_rights.right_matches_operation_context)
    _operation_decisions = staticmethod(manifest_rights.operation_decisions)
    _event_operation_rights = staticmethod(manifest_rights.event_operation_rights)
    _rights_apply = staticmethod(manifest_rights.rights_apply)

    def __init__(
        self,
        *,
        project_root: Path,
        manifest_dir: Path | None = None,
        schema_dir: Path | None = None,
    ) -> None:
        """Настроить пути проекта, реестров и их JSON Schema."""

        self.project_root = Path(project_root).resolve()
        self.manifest_dir = Path(
            manifest_dir or self.project_root / "manifests"
        ).resolve()

        self.schema_dir = Path(
            schema_dir or self.project_root / "manifests" / "schemas"
        ).resolve()

        self.schemas = SchemaCatalog(self.schema_dir)

    def path_for(self, kind: str) -> Path:
        """Вернуть путь к JSONL-файлу реестра выбранного вида."""

        try:
            filename = REGISTRY_FILES[kind]

        except KeyError as exception:
            raise KeyError(f"Неизвестный реестр: {kind}") from exception

        return self.manifest_dir / filename

    def records(self, kind: str) -> list[dict[str, Any]]:
        """Прочитать реестр, проверив JSON Schema и уникальность ID."""

        return list(self._read_kind(kind).values())

    def snapshot_sha256(self, kind: str) -> str:
        """Вернуть детерминированный SHA-256 одного текущего снимка."""

        records = self._read_kind(kind)

        return sha256_bytes(_snapshot_bytes(kind, records))

    def snapshot_hashes(self) -> dict[str, str]:
        """Вернуть SHA-256 всех изменяемых текущих снимков."""

        return {
            kind: self.snapshot_sha256(kind)
            for kind in SNAPSHOT_REGISTRY_FILES
        }

    def preflight(
        self,
        plans: Iterable[ManifestPlan],
        *,
        allow_unresolved_rights: bool = False,
        expected_snapshot_hashes: dict[str, str] | None = None,
        check_current: Callable[[CurrentSnapshot], None] | None = None,
    ) -> CommitResult:
        """Проверить весь пакет без создания каталога, lock-файла и данных."""

        current = {kind: self._read_kind(kind) for kind in REGISTRY_FILES}

        if check_current is not None:
            check_current(current)

        analysis = self._analyze_plans(
            plans,
            current=current,
            allow_unresolved_rights=allow_unresolved_rights,
            expected_snapshot_hashes=expected_snapshot_hashes,
        )

        return CommitResult(
            inserted=analysis.inserted,
            updated=analysis.updated,
            unchanged=analysis.unchanged,
            written_blobs=analysis.blob_state["new"],
            unchanged_blobs=analysis.blob_state["unchanged"],
            snapshot_sha256=self._hash_analyzed_snapshots(analysis.snapshots),
            dry_run=True,
        )

    def commit(
        self,
        plan: ManifestPlan,
        *,
        dry_run: bool = False,
        expected_snapshot_hashes: dict[str, str] | None = None,
        check_current: Callable[[CurrentSnapshot], None] | None = None,
    ) -> CommitResult:
        """Проверить и записать план с защитой обновлений по хешу снимка."""

        if dry_run:
            return self.preflight(
                [plan],
                expected_snapshot_hashes=expected_snapshot_hashes,
                check_current=check_current,
            )

        self.manifest_dir.mkdir(parents=True, exist_ok=True)

        with self._exclusive_lock():
            current = {kind: self._read_kind(kind) for kind in REGISTRY_FILES}

            if check_current is not None:
                check_current(current)

            analysis = self._analyze_plans(
                [plan],
                current=current,
                allow_unresolved_rights=False,
                expected_snapshot_hashes=expected_snapshot_hashes,
            )

            changed_registry_paths = {
                self.path_for(kind)
                for kind in HISTORY_REGISTRY_FILES
                if analysis.history_additions[kind]
            }
            changed_registry_paths.update(
                self.path_for(kind)
                for kind in SNAPSHOT_REGISTRY_FILES
                if analysis.inserted[kind] or analysis.updated[kind]
            )
            original_registry_bytes = {
                path: path.read_bytes() if path.exists() else None
                for path in changed_registry_paths
            }

            new_blob_paths: list[Path] = []

            try:
                written_blobs, unchanged_blobs = write_blobs(
                    self.project_root,
                    plan.blobs,
                    created_paths=new_blob_paths,
                )

                for kind in HISTORY_REGISTRY_FILES:
                    self._atomic_append(
                        self.path_for(kind),
                        analysis.history_additions[kind],
                    )

                for kind in SNAPSHOT_REGISTRY_FILES:
                    if analysis.inserted[kind] or analysis.updated[kind]:
                        self._atomic_replace_snapshot(
                            self.path_for(kind),
                            kind,
                            analysis.snapshots[kind],
                        )

            except Exception:
                # Между несколькими файлами нет общей операции os.replace.
                # При штатной ошибке восстанавливаем весь набор реестров.
                try:
                    self._restore_registry_files(original_registry_bytes)

                finally:
                    remove_new_blobs(new_blob_paths)

                raise

            return CommitResult(
                inserted=analysis.inserted,
                updated=analysis.updated,
                unchanged=analysis.unchanged,
                written_blobs=written_blobs,
                unchanged_blobs=unchanged_blobs,
                snapshot_sha256=self._hash_analyzed_snapshots(analysis.snapshots),
                dry_run=False,
            )

    def freeze(
        self,
        version: str,
        expected_snapshot_hashes: dict[str, str],
    ) -> FreezeResult:
        """Проверить и атомарно зафиксировать неизменяемую версию реестров."""

        destination = frozen_directory(self.manifest_dir, version)

        missing_hashes = set(SNAPSHOT_REGISTRY_FILES) - set(
            expected_snapshot_hashes
        )

        if missing_hashes:
            names = ", ".join(sorted(missing_hashes))
            raise ManifestConflictError(
                f"Для фиксации нужны ожидаемые хеши снимков: {names}"
            )

        destination.parent.mkdir(parents=True, exist_ok=True)

        with self._exclusive_lock():
            if destination.exists():
                raise ManifestConflictError(
                    f"Замороженная версия {version!r} уже существует"
                )

            current = {kind: self._read_kind(kind) for kind in REGISTRY_FILES}
            self._validate_expected_snapshot_hashes(
                current,
                updated={kind: 0 for kind in REGISTRY_FILES},
                expected=expected_snapshot_hashes,
            )
            report = self.audit()

            if not report.ok:
                details = "; ".join(report.errors)
                raise ManifestError(
                    f"Нельзя зафиксировать непроверенные реестры: {details}"
                )

            return write_frozen_version(destination, current, self.schemas)

    def verify_frozen(self, version: str) -> FrozenReport:
        """Сверить файлы замороженной версии с её паспортом и хешем."""

        directory = frozen_directory(self.manifest_dir, version)
        return verify_frozen_version(directory, self.schemas)

    def _analyze_plans(
        self,
        plans: Iterable[ManifestPlan],
        *,
        current: dict[str, dict[str, dict[str, Any]]],
        allow_unresolved_rights: bool,
        expected_snapshot_hashes: dict[str, str] | None,
    ) -> _AnalyzedCommit:
        """Проверить планы и построить новые снимки и дополнения истории."""

        candidate: dict[str, dict[str, dict[str, Any]]] = {
            kind: {} for kind in REGISTRY_FILES
        }

        blob_specs: dict[str, BlobSpec] = {}
        update_reasons = {
            "works": {},
            "artifacts": {},
        }

        for plan in plans:
            normalized = self._normalize_plan(plan)

            for kind in (*SNAPSHOT_REGISTRY_FILES, *PLAN_HISTORY_FIELDS):
                for record_id, record in normalized[kind].items():
                    previous = candidate[kind].get(record_id)
                    if previous is not None and not records_equivalent(kind, previous, record):
                        raise ManifestConflictError(
                            f"{kind}: пакет содержит разные записи "
                            f"с ID {record_id!r}"
                        )

                    candidate[kind].setdefault(record_id, record)

            merge_update_reasons(
                update_reasons["works"],
                plan.work_update_reasons,
                kind="works",
            )

            merge_update_reasons(
                update_reasons["artifacts"],
                plan.artifact_update_reasons,
                kind="artifacts",
            )

            for blob in plan.blobs:
                actual_sha = sha256_bytes(blob.data)

                if actual_sha != blob.sha256:
                    raise ManifestError(
                        f"blob {blob.relative_path}: заявлен SHA-256 "
                        f"{blob.sha256}, "
                        f"получен {actual_sha}"
                    )

                resolve_data_path(self.project_root, blob.relative_path)
                spec = BlobSpec(blob.sha256, len(blob.data), blob.data)
                previous_spec = blob_specs.get(blob.relative_path)

                if previous_spec is not None and previous_spec != spec:
                    raise ManifestConflictError(
                        f"Два разных blob претендуют на путь {blob.relative_path}"
                    )

                blob_specs[blob.relative_path] = spec

        inserted = {kind: 0 for kind in REGISTRY_FILES}
        updated = {kind: 0 for kind in REGISTRY_FILES}
        unchanged = {kind: 0 for kind in REGISTRY_FILES}
        snapshots = {
            kind: dict(current[kind]) for kind in SNAPSHOT_REGISTRY_FILES
        }

        prospective_updates = {
            kind: sum(
                1
                for record_id, record in candidate[kind].items()
                if record_id in current[kind]
                and not records_equivalent(
                    kind,
                    current[kind][record_id],
                    record,
                )
            )
            for kind in SNAPSHOT_REGISTRY_FILES
        }
        self._validate_expected_snapshot_hashes(
            current,
            updated=prospective_updates,
            expected=expected_snapshot_hashes,
        )

        for kind in SNAPSHOT_REGISTRY_FILES:
            for record_id, record in candidate[kind].items():
                existing = current[kind].get(record_id)

                if existing is None:
                    snapshots[kind][record_id] = record
                    inserted[kind] += 1

                elif records_equivalent(kind, existing, record):
                    unchanged[kind] += 1

                else:
                    validate_snapshot_update(
                        kind,
                        existing,
                        record,
                        reason=update_reasons[kind].get(record_id),
                        identity_conflicts={
                            **current["identity_conflicts"],
                            **candidate["identity_conflicts"],
                        },
                        work_aliases={
                            **current["work_aliases"],
                            **candidate["work_aliases"],
                        },
                    )

                    snapshots[kind][record_id] = record
                    updated[kind] += 1

        history_additions = {
            kind: [] for kind in HISTORY_REGISTRY_FILES
        }

        for kind in PLAN_HISTORY_FIELDS:
            self._collect_history_additions(
                kind,
                candidate[kind],
                current[kind],
                history_additions[kind],
                inserted,
                unchanged,
            )

        rights = {
            **current["rights"],
            **candidate["rights"],
        }
        condition_fulfilments = {
            **current["condition_fulfilments"],
            **candidate["condition_fulfilments"],
        }

        self._synthesize_legacy_condition_fulfilments(
            rights,
            condition_fulfilments,
            history_additions["condition_fulfilments"],
            inserted,
        )

        retrieval_events = {
            **current["retrieval_events"],
            **candidate["retrieval_events"],
        }

        self._synthesize_inline_retrieval_events(
            snapshots["artifacts"],
            retrieval_events,
            history_additions["retrieval_events"],
            inserted,
            allow_unresolved_rights=allow_unresolved_rights,
        )

        revision_candidates = build_revision_records(
            self.schemas,
            current=current,
            snapshots=snapshots,
            update_reasons=update_reasons,
            retrieval_events=retrieval_events,
        )

        for kind, records in revision_candidates.items():
            self._collect_history_additions(
                kind,
                records,
                current[kind],
                history_additions[kind],
                inserted,
                unchanged,
            )

        operation_decisions = {
            **current["operation_decisions"],
            **candidate["operation_decisions"],
        }

        build_operation_decisions(
            self.schemas,
            current=current,
            snapshots=snapshots,
            rights=rights,
            retrieval_events=retrieval_events,
            condition_fulfilments=condition_fulfilments,
            operation_decisions=operation_decisions,
            additions=history_additions["operation_decisions"],
            inserted=inserted,
            allow_unresolved_rights=allow_unresolved_rights,
        )

        combined: dict[str, dict[str, dict[str, Any]]] = {
            **snapshots,
            **{
                kind: {
                    **current[kind],
                    **{
                        record[PRIMARY_FIELDS[kind]]: record
                        for record in history_additions[kind]
                    },
                }
                for kind in HISTORY_REGISTRY_FILES
            },
        }

        manifest_relations.validate_relations(
            combined,
            allow_unresolved_rights=allow_unresolved_rights,
        )

        validate_parent_cycles(combined["artifacts"])

        blob_state = self._validate_artifact_payloads(
            combined["artifacts"],
            blob_specs,
            combined["retrieval_events"],
            combined["rights"],
        )

        return _AnalyzedCommit(
            snapshots=snapshots,
            history_additions=history_additions,
            inserted=inserted,
            updated=updated,
            unchanged=unchanged,
            blob_state=blob_state,
        )

    @staticmethod
    def _hash_analyzed_snapshots(
        snapshots: dict[str, dict[str, dict[str, Any]]],
    ) -> dict[str, str]:
        """Вычислить хеши уже проверенных снимков без повторного чтения."""

        return {
            kind: sha256_bytes(_snapshot_bytes(kind, records))
            for kind, records in snapshots.items()
        }

    @staticmethod
    def _validate_expected_snapshot_hashes(
        current: dict[str, dict[str, dict[str, Any]]],
        *,
        updated: dict[str, int],
        expected: dict[str, str] | None,
    ) -> None:
        """Проверить, менялись ли снимки после подготовки плана."""

        supplied = expected or {}

        for kind in supplied:
            if kind not in SNAPSHOT_REGISTRY_FILES:
                raise KeyError(f"Реестр {kind!r} не является текущим снимком")

        for kind in SNAPSHOT_REGISTRY_FILES:
            if updated[kind] and kind not in supplied:
                raise ManifestConflictError(
                    f"{kind}: для обновления нужен expected_snapshot_hashes[{kind!r}]"
                )

            if kind not in supplied:
                continue

            actual = sha256_bytes(_snapshot_bytes(kind, current[kind]))

            if supplied[kind] != actual:
                raise ManifestConcurrencyError(
                    f"{kind}: ожидаемый SHA-256 прежнего снимка не совпадает "
                    f"(ожидался {supplied[kind]}, получен {actual})"
                )

    def _collect_history_additions(
        self,
        kind: str,
        candidates: dict[str, dict[str, Any]],
        current: dict[str, dict[str, Any]],
        additions: list[dict[str, Any]],
        inserted: dict[str, int],
        unchanged: dict[str, int],
    ) -> None:
        """Отделить новые строки неизменяемой истории от точных повторов."""

        primary = PRIMARY_FIELDS[kind]

        for record_id, record in candidates.items():
            self.schemas.validate(kind, record)
            existing = current.get(record_id)

            if existing is None:
                additions.append(record)
                inserted[kind] += 1
                continue

            if existing == record:
                unchanged[kind] += 1
                continue

            raise ManifestConflictError(
                f"{kind}: {primary}={record_id!r} уже существует "
                "с другим содержимым"
            )

    def _synthesize_inline_retrieval_events(
        self,
        artifacts: dict[str, dict[str, Any]],
        retrieval_events: dict[str, dict[str, Any]],
        additions: list[dict[str, Any]],
        inserted: dict[str, int],
        *,
        allow_unresolved_rights: bool,
    ) -> None:
        """Создать события metadata_only для старых встроенных retrievals."""

        for artifact in artifacts.values():
            seen_in_artifact: set[str] = set()

            for retrieval in artifact.get("retrievals", []):
                retrieval_id = retrieval["retrieval_id"]

                if retrieval_id in seen_in_artifact:
                    raise ManifestConflictError(
                        f"artifacts: {artifact['artifact_record_id']} содержит "
                        f"повторный retrieval_id {retrieval_id!r}"
                    )

                seen_in_artifact.add(retrieval_id)
                existing = retrieval_events.get(retrieval_id)

                if existing is not None:
                    validate_retrieval_projection(artifact, retrieval, existing)
                    continue

                if allow_unresolved_rights and not artifact.get("rights_record_ids"):
                    continue

                if not artifact.get("rights_record_ids"):
                    raise ManifestError(
                        f"artifacts: {artifact['artifact_record_id']} не имеет "
                        "записей прав для события получения"
                    )

                event = {
                    "schema_version": "retrieval-events-v1",
                    "retrieval_id": retrieval_id,
                    "created_at": retrieval["retrieved_at"],
                    "request_context_type": "artifact",
                    "request_context_id": artifact["artifact_record_id"],
                    "source_group_id": None,
                    "requested_url": retrieval["retrieved_url"],
                    "final_url": None,
                    "retrieved_at": retrieval["retrieved_at"],
                    "acquisition_method": artifact.get("acquisition_method") or "other",
                    "acquisition_scope": artifact.get("acquisition_scope") or "single",
                    "rights_record_ids": artifact.get("rights_record_ids", []),
                    # Старый формат не сохранял статус и финальный URL.
                    "http_status": None,
                    "response_headers": {},
                    "response_metadata_sha256": retrieval[
                        "response_metadata_sha256"
                    ],
                    "response_path": None,
                    "response_sha256": None,
                    "response_bytes": None,
                    "outcome": "metadata_only",
                    "error_code": None,
                    "error_detail": None,
                }

                self.schemas.validate("retrieval_events", event)
                retrieval_events[retrieval_id] = event
                additions.append(event)
                inserted["retrieval_events"] += 1

    def _synthesize_legacy_condition_fulfilments(
        self,
        rights: dict[str, dict[str, Any]],
        fulfilments: dict[str, dict[str, Any]],
        additions: list[dict[str, Any]],
        inserted: dict[str, int],
    ) -> None:
        """Перенести старые materialized-поля условий в отдельную историю."""

        for right in rights.values():
            satisfied_at = right.get("conditions_satisfied_at")
            evidence_sha256 = right.get("conditions_evidence_sha256")

            if not satisfied_at or not evidence_sha256:
                continue

            subject_type, subject_id = self._legacy_condition_subject(right)

            for condition in right["rights_conditions"]:
                already_recorded = any(
                    item["rights_record_id"] == right["rights_record_id"]
                    and item["condition"] == condition
                    and item["subject_type"] == subject_type
                    and item["subject_id"] == subject_id
                    and item["status"] == "satisfied"
                    for item in fulfilments.values()
                )

                if already_recorded:
                    continue

                expires_at = right.get("rights_expires_at")

                if expires_at:
                    expires_at = f"{expires_at}T23:59:59+00:00"

                payload = {
                    "schema_version": "condition-fulfilments-v1",
                    "created_at": satisfied_at,
                    "rights_record_id": right["rights_record_id"],
                    "condition": condition,
                    "subject_type": subject_type,
                    "subject_id": subject_id,
                    "status": "satisfied",
                    "satisfied_at": satisfied_at,
                    "expires_at": expires_at,
                    "evidence_sha256": evidence_sha256,
                    "supersedes_fulfilment_id": None,
                }
                digest = sha256_bytes(canonical_json(payload).encode("utf-8"))
                payload["fulfilment_id"] = f"condition-fulfilment:{digest}"
                self.schemas.validate("condition_fulfilments", payload)
                fulfilments[payload["fulfilment_id"]] = payload
                additions.append(payload)
                inserted["condition_fulfilments"] += 1

    @staticmethod
    def _legacy_condition_subject(right: dict[str, Any]) -> tuple[str, str]:
        """Выбрать допустимый субъект для переноса старого выполнения условия."""

        scope_type = right["scope_type"]

        if scope_type in {"work", "artifact", "source", "retrieval"}:
            return scope_type, right["scope_id"]

        return "project", PROJECT_SUBJECT_ID

    def audit(self) -> AuditReport:
        """Проверить схемы, внешние ключи, хеши, пути и циклы родителей."""

        errors: list[str] = []
        warnings: list[str] = []
        current: dict[str, dict[str, dict[str, Any]]] = {}

        for kind in REGISTRY_FILES:
            try:
                current[kind] = self._read_kind(kind)

            except (ManifestError, SchemaValidationError) as exception:
                errors.append(str(exception))
                current[kind] = {}

        try:
            manifest_relations.validate_relations(current)

        except ManifestError as exception:
            errors.extend(str(exception).splitlines())

        try:
            self._validate_artifact_payloads(
                current["artifacts"],
                {},
                current["retrieval_events"],
                current["rights"],
            )

        except ManifestError as exception:
            errors.extend(str(exception).splitlines())

        artifact_ids: set[str] = set()

        for record in current["artifacts"].values():
            artifact_id = record.get("artifact_id")

            if artifact_id:
                if artifact_id in artifact_ids:
                    errors.append(
                        f"artifacts: artifact_id {artifact_id!r} не уникален"
                    )

                artifact_ids.add(artifact_id)

            try:
                self._validate_timestamp_order("artifacts", record)

            except ManifestError as exception:
                errors.append(str(exception))

            if record.get("acquisition_status") == "retrieved" and not record.get(
                "rights_record_ids"
            ):
                warnings.append(
                    f"artifacts: {record['artifact_record_id']} получен, "
                    "но права ещё не привязаны"
                )

            if record.get("acquisition_status") == "retrieved" and not record.get(
                "retrievals"
            ):
                warnings.append(
                    f"artifacts: {record['artifact_record_id']} не имеет "
                    "точного события "
                    "получения; происхождение неполно"
                )

        for record in current["works"].values():
            try:
                self._validate_timestamp_order("works", record)

            except ManifestError as exception:
                errors.append(str(exception))

        for record in current["rights"].values():
            try:
                self._validate_timestamp_order("rights", record, updated_required=False)

            except ManifestError as exception:
                errors.append(str(exception))

        try:
            validate_parent_cycles(current["artifacts"])

        except ManifestError as exception:
            errors.append(str(exception))

        if not any(current.values()):
            errors.append(
                "Рабочие реестры works.jsonl, artifacts.jsonl и "
                "rights.jsonl отсутствуют или пусты"
            )

        return AuditReport(
            counts={kind: len(records) for kind, records in current.items()},
            errors=tuple(dict.fromkeys(errors)),
            warnings=tuple(dict.fromkeys(warnings)),
        )

    def _normalize_plan(
        self, plan: ManifestPlan
    ) -> dict[str, dict[str, dict[str, Any]]]:
        """Проверить записи плана и построить индексы по первичным ключам."""

        result: dict[str, dict[str, dict[str, Any]]] = {}

        for kind in (*SNAPSHOT_REGISTRY_FILES, *PLAN_HISTORY_FIELDS):
            primary = PRIMARY_FIELDS[kind]
            index: dict[str, dict[str, Any]] = {}

            for record in getattr(plan, kind):
                self.schemas.validate(kind, record)

                if kind in SNAPSHOT_REGISTRY_FILES or kind == "rights":
                    self._validate_timestamp_order(
                        kind,
                        record,
                        updated_required=kind != "rights",
                    )

                record_id = record[primary]
                previous = index.get(record_id)

                if previous is not None and not records_equivalent(kind, previous, record):
                    raise ManifestConflictError(
                        f"{kind}: план содержит разные записи "
                        f"с ID {record_id!r}"
                    )

                index.setdefault(record_id, record)

            result[kind] = index

        return result

    def _read_kind(self, kind: str) -> dict[str, dict[str, Any]]:
        """Прочитать и строго проверить один JSONL-реестр."""

        path = self.path_for(kind)

        if not path.exists():
            return {}

        raw = path.read_bytes()

        if raw and not raw.endswith(b"\n"):
            raise ManifestError(f"{path}: отсутствует конечный перевод строки")

        try:
            text = raw.decode("utf-8")

        except UnicodeDecodeError as exception:
            raise ManifestError(
                f"{path}: файл не является корректным UTF-8: {exception}"
            ) from exception

        primary = PRIMARY_FIELDS[kind]
        index: dict[str, dict[str, Any]] = {}

        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue

            try:
                record = json.loads(
                    line,
                    object_pairs_hook=object_without_duplicate_keys,
                )

            except (json.JSONDecodeError, DuplicateJsonKeyError) as exception:
                raise ManifestError(
                    f"{path}:{line_number}: некорректный JSON: {exception}"
                ) from exception

            if not isinstance(record, dict):
                raise ManifestError(
                    f"{path}:{line_number}: строка должна быть объектом"
                )

            try:
                self.schemas.validate(kind, record)

            except SchemaValidationError as exception:
                raise SchemaValidationError(
                    f"{path}:{line_number}: {exception}"
                ) from exception

            record_id = record[primary]

            if record_id in index:
                raise ManifestConflictError(
                    f"{path}:{line_number}: повторный {primary}={record_id!r}"
                )

            index[record_id] = record

        return index

    def _validate_artifact_payloads(
        self,
        artifacts: dict[str, dict[str, Any]],
        blob_specs: dict[str, BlobSpec],
        retrieval_events: dict[str, dict[str, Any]],
        rights: dict[str, dict[str, Any]],
    ) -> dict[str, int]:
        """Проверить файлы партии в каталоге проекта."""

        return validate_artifact_payloads(self.project_root, artifacts, blob_specs, retrieval_events, rights)

    @staticmethod
    def _validate_timestamp_order(
        kind: str,
        record: dict[str, Any],
        *,
        updated_required: bool = True,
    ) -> None:
        """Проверить хронологический порядок временных полей записи."""

        created = datetime.fromisoformat(
            record["created_at"].replace("Z", "+00:00")
        )

        if kind == "rights":
            record_id = record[PRIMARY_FIELDS[kind]]
            checked = date.fromisoformat(record["rights_checked_at"])
            now = datetime.now(tz=created.tzinfo)

            if created > now:
                raise ManifestError(
                    f"rights: {record_id}: created_at находится в будущем"
                )

            if checked > now.date():
                raise ManifestError(
                    f"rights: {record_id}: rights_checked_at находится в будущем"
                )

            if checked > created.date():
                raise ManifestError(
                    f"rights: {record_id}: rights_checked_at позже created_at"
                )

            effective_from = record.get("effective_from")
            expires_at = record.get("rights_expires_at")

            if effective_from and expires_at:
                effective = datetime.fromisoformat(effective_from.replace("Z", "+00:00"))

                if effective.date() > date.fromisoformat(expires_at):
                    raise ManifestError(
                        f"rights: {record_id}: effective_from позже окончания действия"
                    )

            satisfied_at = record.get("conditions_satisfied_at")

            if satisfied_at:
                satisfied = datetime.fromisoformat(satisfied_at.replace("Z", "+00:00"))

                if satisfied > created:
                    raise ManifestError(
                        f"rights: {record_id}: conditions_satisfied_at позже created_at"
                    )

            return

        if not updated_required:
            return

        updated = datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00"))

        if created > updated:
            record_id = record[PRIMARY_FIELDS[kind]]
            raise ManifestError(f"{kind}: {record_id}: created_at позже updated_at")

    @staticmethod
    def _atomic_replace_snapshot(
        path: Path,
        kind: str,
        records: dict[str, dict[str, Any]],
    ) -> None:
        """Атомарно заменить полный детерминированный снимок реестра."""

        path.parent.mkdir(parents=True, exist_ok=True)
        data = _snapshot_bytes(kind, records)
        existing = path.read_bytes() if path.exists() else None

        if existing == data:
            return

        replace_file_bytes(path, (data,))

    @staticmethod
    def _atomic_append(path: Path, records: list[dict[str, Any]]) -> None:
        """Атомарно дополнить JSONL через замену целого файла."""

        if not records:
            return

        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.read_bytes() if path.exists() else b""

        if existing and not existing.endswith(b"\n"):
            raise ManifestError(f"{path}: отсутствует конечный перевод строки")

        addition = records_bytes(records)

        replace_file_bytes(path, (existing, addition))

    @staticmethod
    def _restore_registry_files(originals: dict[Path, bytes | None]) -> None:
        """Восстановить реестры после незавершённой многофайловой записи."""

        restoration_errors: list[str] = []

        for path, data in originals.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                    continue

                path.parent.mkdir(parents=True, exist_ok=True)
                replace_file_bytes(path, (data,), suffix=".rollback")

            except OSError as exception:
                restoration_errors.append(f"{path}: {exception}")

        if restoration_errors:
            raise ManifestError(
                "Не удалось восстановить реестры после ошибки записи:\n"
                + "\n".join(restoration_errors)
            )

    @contextmanager
    def _exclusive_lock(self) -> Generator[None, None, None]:
        """Удерживать эксклюзивную межпроцессную блокировку реестров."""

        lock_path = self.manifest_dir / ".registry.lock"

        with lock_path.open("a+b") as lock_file:
            try:
                import fcntl

            except ImportError:  # pragma: no cover - проект запускается на Unix/macOS
                yield
                return

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

            try:
                yield

            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
