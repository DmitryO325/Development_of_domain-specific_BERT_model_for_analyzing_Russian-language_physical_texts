"""Виды реестров, план записи, результаты операций и ошибки хранилища."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SNAPSHOT_REGISTRY_FILES = {
    "works": "works.jsonl",
    "artifacts": "artifacts.jsonl",
}
HISTORY_REGISTRY_FILES = {
    "rights": "rights.jsonl",
    "work_revisions": "work_revisions.jsonl",
    "artifact_revisions": "artifact_revisions.jsonl",
    "retrieval_events": "retrieval_events.jsonl",
    "work_aliases": "work_aliases.jsonl",
    "identity_conflicts": "identity_conflicts.jsonl",
    "operation_decisions": "operation_decisions.jsonl",
    "condition_fulfilments": "condition_fulfilments.jsonl",
}
REGISTRY_FILES = {**SNAPSHOT_REGISTRY_FILES, **HISTORY_REGISTRY_FILES}
PRIMARY_FIELDS = {
    "works": "work_id",
    "artifacts": "artifact_record_id",
    "rights": "rights_record_id",
    "work_revisions": "work_revision_id",
    "artifact_revisions": "artifact_revision_id",
    "retrieval_events": "retrieval_id",
    "work_aliases": "alias_record_id",
    "identity_conflicts": "conflict_id",
    "operation_decisions": "decision_id",
    "condition_fulfilments": "fulfilment_id",
}
PLAN_HISTORY_FIELDS = (
    "rights",
    "retrieval_events",
    "work_aliases",
    "identity_conflicts",
    "operation_decisions",
    "condition_fulfilments",
)
REVISION_KIND_BY_SNAPSHOT = {
    "works": "work_revisions",
    "artifacts": "artifact_revisions",
}
REVISION_ENTITY_FIELD = {
    "works": "work_id",
    "artifacts": "artifact_record_id",
}
FREEZE_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PROJECT_SUBJECT_ID = "ruphysbert"
SCOPE_SPECIFICITY = {
    "source_group": 1,
    "journal": 2,
    "source": 3,
    "work": 4,
    "artifact": 5,
    "retrieval": 6,
}
LOCAL_PDF_TEXT_METHODS = {"plain_text": "pdf", "ocr_text": "pdf_ocr_layout"}


class ManifestError(RuntimeError):
    """Базовая ошибка машинного реестра."""


class ManifestConflictError(ManifestError):
    """Один идентификатор встретился с разным содержимым."""


class ManifestConcurrencyError(ManifestConflictError):
    """Текущий снимок реестра изменился параллельно с планом."""


@dataclass(frozen=True)
class PlannedBlob:
    """Неизменяемые байты, которые нужно положить в data/."""

    relative_path: str
    data: bytes
    sha256: str


@dataclass
class ManifestPlan:
    """Пакет реестровых записей и файлов для совместной проверки."""

    rights: list[dict[str, Any]] = field(default_factory=list)
    works: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    retrieval_events: list[dict[str, Any]] = field(default_factory=list)
    work_aliases: list[dict[str, Any]] = field(default_factory=list)
    identity_conflicts: list[dict[str, Any]] = field(default_factory=list)
    operation_decisions: list[dict[str, Any]] = field(default_factory=list)
    condition_fulfilments: list[dict[str, Any]] = field(default_factory=list)
    work_update_reasons: dict[str, str] = field(default_factory=dict)
    artifact_update_reasons: dict[str, str] = field(default_factory=dict)
    blobs: list[PlannedBlob] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CommitResult:
    """Сводные счётчики предварительной проверки или записи плана."""

    inserted: dict[str, int]
    updated: dict[str, int]
    unchanged: dict[str, int]
    written_blobs: int
    unchanged_blobs: int
    snapshot_sha256: dict[str, str]
    dry_run: bool


@dataclass(frozen=True)
class AuditReport:
    """Результат полного аудита рабочих реестров и файлов корпуса."""

    counts: dict[str, int]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """Показать, завершился ли аудит без ошибок."""

        return not self.errors


@dataclass(frozen=True)
class FreezeResult:
    """Описание созданной неизменяемой версии реестров."""

    version: str
    path: Path
    files: dict[str, str]
    manifest_sha256: str


@dataclass(frozen=True)
class FrozenReport:
    """Результат проверки ранее зафиксированной версии реестров."""

    version: str
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        """Показать, совпадают ли файлы версии с паспортом фиксации."""

        return not self.errors
