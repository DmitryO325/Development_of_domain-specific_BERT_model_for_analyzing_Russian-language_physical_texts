"""Локальное извлечение из инвентарных PDF, повторно рассмотренных по DEC-025."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Any

from . import manifest_indexes
from .derived_text_rights import (
    STORAGE_CONDITIONS,
    DerivedTextApproval,
    _build_fulfilment,
    _build_storage_right,
    _local_path,
    _require_storage_conditions,
    _rights_state,
    _timestamp,
    _verified_file,
    _work_for_parent,
)
from .reviewed_extraction_evidence import (
    EVIDENCE_DIRECTORY,
    ReviewedStorageRights,
    reviewed_origin_matches,
    reviewed_right_scope,
    reviewed_storage_condition,
    reviewed_storage_evidence,
    reviewed_storage_id,
    validate_scope_member,
)
from .manifests import (
    CommitResult, CurrentSnapshot, ManifestConflictError, ManifestPlan, ManifestStore, PlannedBlob, sha256_bytes,
)
from .reviewed_pdf_storage import load_reviewed_pdf_approval


class ReviewedTextApproval(DerivedTextApproval):
    """Состав партии и результаты сверки HTTP для исходных PDF со статусом recorded."""

    @property
    def reviews_recorded_pdf(self) -> bool:
        """Разрешить проверку инвентарного PDF по отдельному решению о хранении."""

        return True

    @cached_property
    def _candidate_by_pdf(self) -> dict[str, dict[str, Any]]:
        """Связать контрольную сумму каждого PDF с единственной строкой согласования."""

        return {row["pdf_sha256"]: row for row in self.candidates}

    def commit_inputs(self, store: ManifestStore, artifacts: list[dict[str, Any]]) -> ReviewedTextInputs:
        """Запомнить перед извлечением только работы, PDF и прежние производные согласованной партии."""

        works = {row["work_id"]: row for row in self._records(store, "works")}
        return ReviewedTextInputs(
            works, {row["artifact_id"]: row for row in artifacts if row.get("artifact_id") and row["work_id"] in works},
        )

    def _records(self, store: ManifestStore, kind: str) -> list[dict[str, Any]]:
        """Держать нужную часть прочитанного реестра до изменения его файла."""

        path = store.path_for(kind)
        key = (store.manifest_dir.resolve(), kind)

        try:
            stat = path.stat()
            version = (
                f"{stat.st_ino}:{stat.st_size}:{stat.st_ctime_ns}:{stat.st_mtime_ns}"
            )
        except FileNotFoundError:
            version = "missing"

        previous = self._records_cache.get(key)

        if previous is not None and previous[0] == version:
            return previous[1]

        records = store.records(kind)
        identifiers = {
            "artifacts": ("work_id", "work_id"),
            "works": ("work_id", "work_id"),
            "retrieval_events": ("retrieval_id", "retrieval_id"),
            "operation_decisions": ("subject_id", "pdf_artifact_record_id"),
        }

        if kind in identifiers:
            record_field, candidate_field = identifiers[kind]
            accepted = {row[candidate_field] for row in self.candidates}
            records = [row for row in records if row[record_field] in accepted]

        self._records_cache[key] = (version, records)

        return records

    @cached_property
    def _history_indexes(
        self,
    ) -> dict[str, tuple[list[dict[str, Any]], manifest_indexes.HistoricalRecordsBySubject]]:
        """Хранить индексы вместе с теми снимками реестров, из которых они построены."""

        return {}

    def _history_index(
        self, store: ManifestStore, kind: str, identifier: str, subject: str, previous: str,
    ) -> manifest_indexes.HistoricalRecordsBySubject:
        """Перестроить индекс, если реестр изменился между двумя PDF."""

        records = self._records(store, kind)
        cached = self._history_indexes.get(kind)
        if cached is not None and cached[0] is records:
            return cached[1]

        index = manifest_indexes.HistoricalRecordsBySubject(
            {row[identifier]: row for row in records}, subject, previous,
        )
        self._history_indexes[kind] = (records, index)
        return index

    def _applicable_history(
        self, store: ManifestStore, work: dict[str, Any], artifact: dict[str, Any], at: datetime,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Отобрать области PDF и всю историю замен прав и исполнения их условий."""

        subjects = manifest_indexes.rights_subjects(work, artifact)
        rights = self._history_index(
            store, "rights", "rights_record_id", "scope_id", "supersedes_rights_record_id",
        ).select(subjects)
        applicable = [
            right for right in store._rights_active_at(rights, at) if store._rights_apply(right, work, artifact)
        ]
        fulfilments = self._history_index(
            store, "condition_fulfilments", "fulfilment_id", "rights_record_id", "supersedes_fulfilment_id",
        ).select({right["rights_record_id"] for right in applicable})

        return applicable, fulfilments

    def validate_parent(
        self,
        parent: dict[str, Any],
        *,
        store: ManifestStore,
        at: str,
    ) -> None:
        """Перед обработкой проверить байты, происхождение и действующее решение о хранении."""

        timestamp = _timestamp(at)
        candidate = self._candidate_by_pdf.get(parent.get("sha256", ""))

        if timestamp < _timestamp(self.approval["recorded_at"]) or candidate is None:
            raise ValueError("PDF вне состава или срока согласования DEC-025")

        if (
            parent.get("acquisition_status") != "recorded"
            or parent.get("parent_artifact_id") is not None
            or parent.get("representation") != "pdf"
            or parent.get("content_role") != "full_text"
            or parent.get("artifact_id") != candidate["pdf_artifact_id"]
        ):
            raise ValueError("Инвентарный PDF не совпадает с согласованной карточкой")

        stored = self._records(store, "artifacts")

        if parent not in stored:
            raise ValueError("Инвентарный PDF не совпадает с записью реестра")

        work = _work_for_parent(self, store, parent)

        if (
            work.get("duplicate_of_work_id")
            or work["source_id"] != candidate["source_id"]
            or work["source_group_id"] != candidate["source_group_id"]
            or work["genre"] != candidate["genre"]
            or work["eligibility_status"] != candidate["work_eligibility_status"]
        ):
            raise ValueError("Работа или её статус изменились после согласования")

        pdf_path = _local_path(self.project_root, candidate["pdf_path"], prefix="data")
        pdf_bytes = pdf_path.read_bytes()

        if (
            sha256_bytes(pdf_bytes) != parent["sha256"]
            or len(pdf_bytes) != parent["bytes"]
        ):
            raise ValueError("Локальные байты PDF не совпадают с согласованным файлом")

        event = self.event_for_parent(parent, store)
        expected = reviewed_storage_evidence(
            parent, parent, event, self.approval_sha256
        )
        right_id = reviewed_storage_id(parent)
        applicable, fulfilments = self._applicable_history(store, work, parent, timestamp)
        _require_storage_conditions(
            store,
            applicable,
            fulfilments,
            work,
            parent,
            timestamp,
            required=True,
        )
        matching = [
            right for right in applicable if right["rights_record_id"] == right_id
        ]

        if (
            len(matching) != 1
            or matching[0]["rights_evidence_sha256"] != sha256_bytes(expected)
            or reviewed_right_scope(parent, matching[0], right_id)
            != self.approval_sha256
        ):
            raise ValueError(
                "Основание хранения PDF не привязано к этой проверенной партии"
            )

        digest = sha256_bytes(expected)
        _verified_file(self.project_root, f"{EVIDENCE_DIRECTORY}/{digest}.json", digest)
        self._check_storage_decision(parent, right_id, store, timestamp)

        for child in stored:
            if child.get("parent_artifact_id") == parent["artifact_id"]:
                own_right = reviewed_storage_id(child, parent_sha256=parent["sha256"])

                if own_right not in child["rights_record_ids"]:
                    raise ValueError(
                        "Для PDF уже зарегистрирован TXT вне данного согласования"
                    )

    def event_for_parent(
        self, parent: dict[str, Any], store: ManifestStore
    ) -> dict[str, Any]:
        """Найти единственное зафиксированное получение именно проверенного PDF."""

        candidate = self._candidate_by_pdf[parent["sha256"]]
        event_id = candidate["retrieval_id"]
        events = [
            row
            for row in self._records(store, "retrieval_events")
            if row["retrieval_id"] == event_id
        ]

        if (
            len(events) != 1
            or not reviewed_origin_matches(parent, events[0])
            or [item["retrieval_id"] for item in parent["retrievals"]] != [event_id]
        ):
            raise ValueError("Происхождение PDF расходится со сверкой HTTP партии")

        validate_scope_member(
            parent, events[0], candidate, self.review[parent["sha256"]]
        )

        return events[0]

    def _check_storage_decision(
        self,
        parent: dict[str, Any],
        right_id: str,
        store: ManifestStore,
        timestamp: datetime,
    ) -> None:
        """Убедиться, что для хранения PDF действительно записано разрешающее решение."""

        decisions = [
            item
            for item in self._records(store, "operation_decisions")
            if item["subject_type"] == "artifact"
            and item["subject_id"] == parent["artifact_record_id"]
            and item["operation"] == "storage"
            and max(
                _timestamp(item[field])
                for field in ("created_at", "decision_at", "knowledge_cutoff_at")
            )
            <= timestamp
        ]
        superseded = {item["supersedes_decision_id"] for item in decisions}
        active = [item for item in decisions if item["decision_id"] not in superseded]

        if (
            len(active) != 1
            or active[0]["status"] != "allowed"
            or right_id not in active[0]["rights_record_ids"]
        ):
            raise ValueError(
                "Не записано действующее решение о хранении конкретного PDF по DEC-025"
            )


def load_reviewed_text_scope(path: Path, *, project_root: Path) -> ReviewedTextApproval:
    """Применить тот же проверенный пакет, что и при регистрации хранения PDF."""

    package = load_reviewed_pdf_approval(path, project_root=project_root)

    return ReviewedTextApproval(
        project_root,
        path,
        package.approval_sha256,
        package.approval,
        tuple(package.candidates.values()),
        package.http_review_by_pdf,
        package.approval["http_review_sha256"],
    )


@dataclass(frozen=True)
class ReviewedTextInputs:
    """Снимок входов OCR для точечной проверки перед записью готовых байтов."""

    works: dict[str, dict[str, Any]]
    artifacts: dict[str, dict[str, Any]]

    def commit(self, store: ManifestStore, plan: ManifestPlan, *, dry_run: bool) -> CommitResult:
        """Добавить результаты OCR через обычную транзакцию после сверки её текущего снимка."""

        def check_current(current: CurrentSnapshot) -> None:
            """Проверить выбранные входы в том же снимке, к которому будет присоединён TXT."""

            self._check_additions(plan, current)

        return store.commit(plan, dry_run=dry_run, check_current=check_current)

    def _check_additions(self, plan: ManifestPlan, current: CurrentSnapshot) -> None:
        """Допустить только новые или идентичные TXT с действующими условиями хранения."""

        if (
            plan.works or plan.retrieval_events or plan.operation_decisions or plan.work_aliases
            or plan.identity_conflicts or plan.work_update_reasons or plan.artifact_update_reasons
        ):
            raise ManifestConflictError("Пакет DEC-025 может только добавлять проверенные тексты и их хранение")

        selected = {child["parent_artifact_id"] for child in plan.artifacts}
        texts = {child["artifact_id"]: child for child in plan.artifacts}
        right_ids = {right_id for child in texts.values() for right_id in child["rights_record_ids"]}

        if (
            any(right["rights_record_id"] not in right_ids for right in plan.rights)
            or any(item["rights_record_id"] not in right_ids for item in plan.condition_fulfilments)
        ):
            raise ManifestConflictError("В пакет TXT включено постороннее право или условие")

        versions = {}
        for existing in current["artifacts"].values():
            parent_id = existing.get("parent_artifact_id")
            if parent_id not in selected:
                continue

            artifact_id = existing["artifact_id"]
            if self.artifacts.get(artifact_id) != existing and texts.get(artifact_id) != existing:
                raise ManifestConflictError("После начала извлечения изменился или появился производный файл этого PDF")

            version = (parent_id, existing.get("extraction_version"))
            versions[version] = artifact_id

        permissions = ReviewedStorageRights(
            {**current["rights"], **{row["rights_record_id"]: row for row in plan.rights}},
            {**current["condition_fulfilments"], **{row["fulfilment_id"]: row for row in plan.condition_fulfilments}},
        )
        parent_record_ids = {
            self.artifacts[parent_id]["artifact_record_id"] for parent_id in selected if parent_id in self.artifacts
        }
        decisions = {
            key: row for key, row in current["operation_decisions"].items()
            if row["subject_type"] == "artifact" and row["subject_id"] in parent_record_ids
            and row["operation"] == "storage"
        }
        active = manifest_indexes.active_decisions_by_subject(
            decisions, {row["supersedes_decision_id"] for row in decisions.values()},
        )
        now = datetime.now(timezone.utc)

        for child in plan.artifacts:
            parent = self.artifacts.get(child["parent_artifact_id"])
            work = self.works.get(child["work_id"])

            if (
                parent is None or parent["acquisition_status"] != "recorded"
                or parent != current["artifacts"].get(parent["artifact_record_id"])
                or work is None or work != current["works"].get(work["work_id"])
                or work["work_id"] != parent["work_id"] or work.get("duplicate_of_work_id")
                or work["eligibility_status"] != "quarantined"
            ):
                raise ManifestConflictError("Работа или исходный PDF изменились после начала извлечения")

            version = (parent["artifact_id"], child["extraction_version"])
            if versions.setdefault(version, child["artifact_id"]) != child["artifact_id"]:
                raise ManifestConflictError("Для этого PDF уже получен другой TXT той же версии")

            parent_right = reviewed_storage_id(parent)
            child_right = reviewed_storage_id(child, parent_sha256=parent["sha256"])
            storage = active.get(("artifact", parent["artifact_record_id"], "storage"), [])

            if (
                child["rights_record_ids"] != [child_right]
                or len(storage) != 1 or storage[0]["status"] != "allowed"
                or parent_right not in storage[0]["rights_record_ids"]
                or not permissions.permits(parent, work, parent_right, now)
                or not permissions.permits(child, work, child_right, now)
            ):
                raise ManifestConflictError("На момент записи TXT изменились решение хранения или применимые условия")


def attach_reviewed_text_storage(
    plan: ManifestPlan,
    scope: DerivedTextApproval,
    parent: dict[str, Any],
    store: ManifestStore,
    at: str,
) -> ManifestPlan:
    """Привязать условное хранение к конкретным байтам TXT, PDF, событию и решению DEC-025."""

    if not isinstance(scope, ReviewedTextApproval):
        raise ValueError("Требуется проверенный пакет DEC-025")

    child = plan.artifacts[0]
    right_id = reviewed_storage_id(child, parent_sha256=parent["sha256"])
    event = scope.event_for_parent(parent, store)
    evidence = reviewed_storage_evidence(child, parent, event, scope.approval_sha256)
    digest = sha256_bytes(evidence)
    path = f"{EVIDENCE_DIRECTORY}/{digest}.json"
    conditions = (
        *STORAGE_CONDITIONS,
        reviewed_storage_condition(scope.approval_sha256),
    )
    right = _build_storage_right(
        right_id,
        child,
        child["created_at"],
        digest,
        decision_id="DEC-025",
        conditions=conditions,
    )
    existing = [
        row
        for row in scope._records(store, "rights")
        if row["rights_record_id"] == right_id
    ]

    if existing:
        if existing != [right] or child["rights_record_ids"] != [right_id]:
            raise ValueError(
                "Существующее основание TXT относится к другому согласованию"
            )

        active_rights, _ = _rights_state(scope, store, _timestamp(at))

        if right not in active_rights:
            raise ValueError("Основание хранения этого TXT заменено или истекло")

        _verified_file(scope.project_root, path, digest)

    else:
        if _timestamp(child["created_at"]) != _timestamp(at):
            raise ValueError(
                "Основание хранения TXT должно иметь фактическую дату извлечения"
            )

        plan.rights.append(right)
        plan.condition_fulfilments.extend(
            _build_fulfilment(right, item) for item in conditions
        )
        plan.blobs.append(PlannedBlob(path, evidence, digest))

    child["rights_record_ids"] = [right_id]

    return plan
