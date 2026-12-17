"""Текущая регистрация закрытого хранения проверенных PDF по DEC-025."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import manifest_indexes, manifest_rights
from . import reviewed_extraction_evidence as evidence
from .manifest_io import object_without_duplicate_keys, record_sha256, sha256_bytes, sha256_file, sorted_records_bytes
from .manifests import CommitResult, ManifestPlan, ManifestStore, PlannedBlob, _AnalyzedCommit


@dataclass(frozen=True)
class ReviewedPdfApproval:
    """Согласование, точный состав партии и исходные байты её свидетельств."""

    approval: dict[str, Any]
    candidates: dict[str, dict[str, Any]]
    http_review_by_pdf: dict[str, dict[str, Any]]
    approval_sha256: str
    blobs: tuple[PlannedBlob, ...]


def _blob(data: bytes, suffix: str) -> PlannedBlob:
    """Привязать путь неизменяемого свидетельства к его содержимому."""

    digest = sha256_bytes(data)
    return PlannedBlob(f"{evidence.EVIDENCE_DIRECTORY}/{digest}.{suffix}", data, digest)


def _path(root: Path, value: str | Path) -> Path:
    """Проверить, что файл после разрешения ссылок находится в проекте."""

    path = (root / value).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Файл свидетельства находится вне проекта: {value}")

    return path


def _object(data: bytes) -> dict[str, Any]:
    """Прочитать ровно один объект без повторения ключей JSON."""

    record = json.loads(data, object_pairs_hook=object_without_duplicate_keys)
    if not isinstance(record, dict):
        raise ValueError("Ожидался JSON-объект свидетельства")

    return record


def _timestamp(value: str) -> datetime:
    """Прочитать дату операции вместе с часовым поясом."""

    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Дата согласования должна включать часовой пояс")

    return timestamp


def load_reviewed_pdf_approval(path: Path, *, project_root: Path) -> ReviewedPdfApproval:
    """Сверить состав согласования с хешами списков и обзора источников."""

    root = project_root.resolve()
    approval_blob = _blob(_path(root, path).read_bytes(), "json")
    if approval_blob.sha256 not in evidence.APPROVED_SCOPE_HASHES:
        raise ValueError("SHA-256 согласования не входит в утверждённую партию DEC-025")

    approval = _object(approval_blob.data)
    blobs = [approval_blob]
    for name, suffix in (("candidate", "jsonl"), ("http_review", "jsonl"), ("source_review", "json")):
        blob = _blob(_path(root, approval[f"{name}_file"]).read_bytes(), suffix)
        if blob.sha256 != approval[f"{name}_sha256"]:
            raise ValueError(f"Не совпадает SHA-256 файла {name}")

        blobs.append(blob)

    content = {(blob.sha256, Path(blob.relative_path).suffix[1:]): blob.data for blob in blobs}

    def read_evidence(digest: str, suffix: str) -> bytes:
        """Передать проверяющему модулю точные байты, предназначенные для реестра."""

        return content[(digest, suffix)]

    approval, candidates, reviews = evidence.read_reviewed_scope(approval_blob.sha256, read_evidence)
    return ReviewedPdfApproval(approval, candidates, reviews, approval_blob.sha256, tuple(blobs))


def _verified_event(
    parent: dict[str, Any], work: dict[str, Any], candidate: dict[str, Any],
    review: dict[str, Any], events: dict[str, dict[str, Any]], root: Path,
) -> dict[str, Any]:
    """Сверить текущую карточку, происхождение и фактические байты PDF с проверкой."""

    event = events[candidate["retrieval_id"]]
    evidence.validate_scope_member(parent, event, candidate, review)
    if (
        parent["representation"] != "pdf" or parent["acquisition_status"] != "recorded"
        or parent["parent_artifact_id"] is not None or not evidence.reviewed_origin_matches(parent, event)
        or event["acquisition_method"] != "crawler" or event["acquisition_scope"] != "bulk"
        or work["source_id"] != candidate["source_id"] or work["source_group_id"] != candidate["source_group_id"]
        or work["eligibility_status"] != "quarantined" or work.get("duplicate_of_work_id")
        or len(parent["retrievals"]) != 1 or parent["retrievals"][0]["retrieval_id"] != event["retrieval_id"]
    ):
        raise ValueError(f"Текущий PDF или историческое получение расходятся с проверкой: {candidate['pdf_sha256']}")

    file_path = _path(root, parent["path"])
    if file_path.stat().st_size != parent["bytes"] or sha256_file(file_path) != parent["sha256"]:
        raise ValueError(f"Исходные байты PDF изменились: {parent['path']}")

    return event


def _storage_right(parent: dict[str, Any], at: str, scope_digest: str, proof: PlannedBlob) -> dict[str, Any]:
    """Ограничить текущее основание точными байтами одного исходного PDF."""

    return {
        "schema_version": "rights-v1", "created_at": at,
        "rights_record_id": evidence.reviewed_storage_id(parent),
        "scope_type": "artifact", "scope_id": parent["artifact_record_id"],
        "operation": "storage", "status": "conditional",
        "access_basis": "DEC-012 и DEC-025. Закрытое хранение конкретного ранее учтённого PDF.",
        "basis_type": "lawful_access_research_assumption", "acquisition_method": None,
        "acquisition_scope": None, "terms_url": None, "rights_checked_at": _timestamp(at).date().isoformat(),
        "derivative_scope": None, "rights_conditions": [evidence.reviewed_storage_condition(scope_digest)],
        "conditions_satisfied_at": None, "conditions_evidence_sha256": None, "rights_evidence_sha256": proof.sha256,
        "rights_expires_at": None, "supersedes_rights_record_id": None,
    }


def _fulfilment(right: dict[str, Any]) -> dict[str, Any]:
    """Сохранить свидетельство выполненного условия по этому PDF."""

    condition = right["rights_conditions"][0]
    digest = record_sha256({"rights_record_id": right["rights_record_id"], "condition": condition})
    return {
        "schema_version": "condition-fulfilments-v1", "fulfilment_id": f"fulfilment:reviewed-pdf:{digest}",
        "created_at": right["created_at"], "rights_record_id": right["rights_record_id"], "condition": condition,
        "subject_type": "artifact", "subject_id": right["scope_id"], "status": "satisfied",
        "satisfied_at": right["created_at"], "expires_at": None, "evidence_sha256": right["rights_evidence_sha256"],
        "supersedes_fulfilment_id": None,
    }


def _check_previous_decisions(
    active: dict[tuple[str, str, str], list[dict[str, Any]]],
    artifact_id: str, retrieval_id: str, existing_right_id: str | None,
) -> None:
    """Сохранить прежние решения получения и проверить право хранения при повторе."""

    for subject_type, subject_id, operation in (
        ("artifact", artifact_id, "acquisition"), ("retrieval", retrieval_id, "acquisition"),
        ("retrieval", retrieval_id, "storage"), ("artifact", artifact_id, "storage"),
    ):
        items = active.get((subject_type, subject_id, operation), [])
        own_storage = existing_right_id is not None and subject_type == "artifact" and operation == "storage"
        expected = "allowed" if own_storage else "unknown"

        if len(items) != 1 or items[0]["status"] != expected:
            raise ValueError(f"Исходное решение {operation} по {subject_id} изменилось")

        if own_storage and items[0]["rights_record_ids"] != [existing_right_id]:
            raise ValueError(f"Текущее решение хранения ссылается на другое право: {artifact_id}")


def _check_current_restrictions(
    active_rights: Iterable[dict[str, Any]], fulfilments: dict[str, dict[str, Any]],
    work: dict[str, Any], parent: dict[str, Any], event: dict[str, Any], now: datetime,
) -> None:
    """Отклонить противоречащие условия сайта, статьи, файла или конкретной загрузки."""

    for other in active_rights:
        operation = other["operation"]
        if operation not in {"acquisition", "storage"}:
            continue

        if not manifest_rights.right_applies_to_event(other, event, work, parent):
            continue

        if not manifest_rights.right_matches_operation_context(other, parent, operation):
            continue

        if other["scope_type"] == "retrieval":
            permitted = manifest_rights.right_permits_event(other, fulfilments, event, work, parent, at=now)
        else:
            permitted = manifest_rights.right_permits_at(other, fulfilments, work, parent, at=now)

        if not permitted:
            raise ValueError(f"Обнаружено действующее ограничение: {other['rights_record_id']}")


def _populate_plan(
    plan: ManifestPlan, approval: ReviewedPdfApproval, current: dict[str, dict[str, dict[str, Any]]], root: Path,
) -> None:
    """Построить весь план по единому снимку с проверкой старых и действующих решений."""

    approved_at = _timestamp(approval.approval["recorded_at"])
    now = datetime.now(timezone.utc)
    active_rights = {
        right["rights_record_id"]: right for right in manifest_rights.rights_active_at(current["rights"], now)
    }
    rights_by_subject = manifest_indexes.HistoricalRecordsBySubject(
        active_rights, "scope_id", "supersedes_rights_record_id",
    )
    fulfilments_by_right = manifest_indexes.HistoricalRecordsBySubject(
        current["condition_fulfilments"], "rights_record_id", "supersedes_fulfilment_id",
    )
    decisions = current["operation_decisions"]
    superseded = {decision["supersedes_decision_id"] for decision in decisions.values()}
    active = manifest_indexes.active_decisions_by_subject(decisions, superseded)
    plan.blobs.extend(approval.blobs)

    for digest, candidate in approval.candidates.items():
        artifact_id = candidate["pdf_artifact_record_id"]
        parent = current["artifacts"][artifact_id]
        work = current["works"][candidate["work_id"]]
        event = _verified_event(
            parent, work, candidate, approval.http_review_by_pdf[digest], current["retrieval_events"], root,
        )
        proof = _blob(evidence.reviewed_storage_evidence(parent, parent, event, approval.approval_sha256), "json")
        right_id = evidence.reviewed_storage_id(parent)
        existing = current["rights"].get(right_id)
        at = existing["created_at"] if existing else now.isoformat()
        timestamp = _timestamp(at)
        if not approved_at <= timestamp <= now:
            raise ValueError("Дата решения хранения расходится с датой согласования")

        right = _storage_right(parent, at, approval.approval_sha256, proof)
        fulfilment = _fulfilment(right)

        _check_previous_decisions(active, artifact_id, event["retrieval_id"], right_id if existing else None)
        subjects = manifest_indexes.rights_subjects(work, parent)
        subjects.add(event["retrieval_id"])
        relevant_rights = rights_by_subject.select(subjects)
        relevant_fulfilments = fulfilments_by_right.select(set(relevant_rights))
        _check_current_restrictions(relevant_rights.values(), relevant_fulfilments, work, parent, event, now)

        plan.blobs.append(proof)
        if existing:
            if (
                existing != right or right_id not in parent["rights_record_ids"] or right_id not in active_rights
                or current["condition_fulfilments"].get(fulfilment["fulfilment_id"]) != fulfilment
            ):
                raise ValueError(f"Право или его свидетельство расходится с данным согласованием: {right_id}")

            continue

        if timestamp <= _timestamp(parent["updated_at"]) or timestamp <= _timestamp(event["retrieved_at"]):
            raise ValueError("Текущее решение хранения должно следовать за регистрацией и получением PDF")

        plan.rights.append(right)
        plan.condition_fulfilments.append(fulfilment)
        plan.artifacts.append({
            **parent, "updated_at": at, "rights_record_ids": sorted([*parent["rights_record_ids"], right_id]),
        })
        plan.artifact_update_reasons[artifact_id] = "DEC-025. Текущее согласование закрытого хранения исходного PDF."


class _ReviewedPdfStore(ManifestStore):
    """Построить план после чтения того же снимка, который проверяет и пишет ManifestStore."""

    def __init__(self, store: ManifestStore, approval_path: Path) -> None:
        """Использовать существующую схему проекта и путь к текущему согласованию."""

        super().__init__(project_root=store.project_root, manifest_dir=store.manifest_dir, schema_dir=store.schema_dir)
        self.approval_path = approval_path

    def _analyze_plans(
        self, plans: Iterable[ManifestPlan], *, current: dict[str, dict[str, dict[str, Any]]],
        allow_unresolved_rights: bool, expected_snapshot_hashes: dict[str, str] | None,
    ) -> _AnalyzedCommit:
        """Перепроверить файлы и ограничения внутри блокировки реестра при записи."""

        approval = load_reviewed_pdf_approval(self.approval_path, project_root=self.project_root)
        # commit записывает файлы из полученного экземпляра, проверка и запись используют один план.
        (plan,) = plans
        _populate_plan(plan, approval, current, self.project_root)
        expected = {"artifacts": sha256_bytes(sorted_records_bytes(current["artifacts"]))} if plan.artifacts else None
        return super()._analyze_plans(
            [plan], current=current, allow_unresolved_rights=False, expected_snapshot_hashes=expected,
        )


def register_reviewed_pdf_storage(store: ManifestStore, approval_path: Path, *, apply: bool = False) -> CommitResult:
    """Проверить партию или атомарно зарегистрировать только текущее хранение её PDF."""

    return _ReviewedPdfStore(store, approval_path).commit(ManifestPlan(), dry_run=not apply)


def main() -> None:
    """Запустить локальную проверку или регистрацию согласованной партии."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval", required=True, type=Path, help="Согласование DEC-025 в JSON")
    parser.add_argument("--apply", action="store_true", help="Записать проверенный план в рабочие реестры")
    args = parser.parse_args()
    store = ManifestStore(project_root=Path(__file__).resolve().parents[2])
    result = register_reviewed_pdf_storage(store, args.approval, apply=args.apply)
    summary = {
        "записано": not result.dry_run, "новые": result.inserted,
        "обновлены": result.updated, "новых_файлов": result.written_blobs,
    }
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
