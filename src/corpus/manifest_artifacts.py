"""Проверка происхождения, содержимого и путей файлов корпуса."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import reviewed_extraction_evidence as reviewed
from .manifest_io import sha256_bytes, sha256_file
from .manifest_types import LOCAL_PDF_TEXT_METHODS, ManifestConflictError, ManifestError, PlannedBlob


@dataclass(frozen=True)
class BlobSpec:
    """Ожидаемые хеш и размер одного файлового объекта."""

    sha256: str
    size: int
    data: bytes | None = field(default=None, compare=False, repr=False)


def validate_retrieval_projection(
    artifact: dict[str, Any],
    retrieval: dict[str, Any],
    event: dict[str, Any],
) -> None:
    """Сверить адрес, время и хеш метаданных с исходным событием получения."""

    projected = {
        "retrieval_id": event["retrieval_id"],
        "retrieved_url": event.get("final_url") or event["requested_url"],
        "retrieved_at": event["retrieved_at"],
        "response_metadata_sha256": event["response_metadata_sha256"],
    }

    if retrieval != projected:
        raise ManifestConflictError(
            f"artifacts: retrieval {retrieval['retrieval_id']!r} записи "
            f"{artifact['artifact_record_id']!r} не совпадает с журналом"
        )


def is_local_pdf_text_derivative(
    artifact: dict[str, Any],
    artifacts_by_id: dict[str, dict[str, Any]],
    retrieval_events: dict[str, dict[str, Any]],
    rights: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """Отделить подтверждённое локальное извлечение от нового получения исходника."""

    if (
        not artifact.get("parent_artifact_id")
        or artifact.get("representation") not in LOCAL_PDF_TEXT_METHODS
        or artifact.get("extraction_method") not in LOCAL_PDF_TEXT_METHODS.values()
    ):
        return False

    return local_pdf_text_derivation_error(artifact, artifacts_by_id, retrieval_events, rights) is None


def local_pdf_text_derivation_error(
    artifact: dict[str, Any],
    artifacts_by_id: dict[str, dict[str, Any]],
    retrieval_events: dict[str, dict[str, Any]],
    rights: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    """Проверить PDF-родителя, точное происхождение и время локального текста."""

    parent_id = artifact.get("parent_artifact_id")
    parent = artifacts_by_id.get(parent_id) if isinstance(parent_id, str) else None

    if (
        parent is None
        or parent.get("representation") != "pdf"
        or parent.get("parent_artifact_id") is not None
        or parent.get("acquisition_status") not in {"retrieved", "recorded"}
        or parent.get("work_id") != artifact.get("work_id")
        or parent.get("artifact_id") == artifact.get("artifact_id")
    ):
        return "локальный текст требует исходный PDF retrieved той же работы без родителя"

    if (
        artifact.get("acquisition_status") != "retrieved"
        or artifact.get("extraction_status") != "succeeded"
        or LOCAL_PDF_TEXT_METHODS.get(artifact.get("representation", "")) != artifact.get("extraction_method")
        or any(artifact.get(field) != parent.get(field) for field in ("acquisition_method", "acquisition_scope"))
    ):
        return "метод, статус или контекст локального извлечения не соответствует PDF-родителю"

    parent_retrievals = {entry["retrieval_id"]: entry for entry in parent.get("retrievals", [])}
    child_retrievals = artifact.get("retrievals", [])

    if not parent_retrievals or not child_retrievals:
        return "локальный текст должен сохранять непустое происхождение от PDF"

    recorded = parent["acquisition_status"] == "recorded"

    if recorded and (len(child_retrievals) != 1 or artifact.get("content_role") != "full_text"):
        return "для recorded нужен полный TXT с точным проверенным событием PDF"

    seen_retrievals: set[str] = set()
    successful_origins: list[datetime] = []

    for entry in child_retrievals:
        retrieval_id = entry["retrieval_id"]
        event = retrieval_events.get(retrieval_id)

        if retrieval_id in seen_retrievals or parent_retrievals.get(retrieval_id) != entry or event is None:
            return "происхождение локального текста не является точным подмножеством происхождения PDF"

        seen_retrievals.add(retrieval_id)

        try:
            validate_retrieval_projection(artifact, entry, event)

        except ManifestConflictError:
            return "ссылка локального текста не соответствует реальному событию получения PDF"

        if recorded:
            scope = _reviewed_derivation_scope(artifact, parent, event, rights or {})
            if scope is None:
                return "производные от recorded требуют точечных оснований DEC-025 на PDF и TXT"

            successful_origins.append(datetime.fromisoformat(event["retrieved_at"].replace("Z", "+00:00")))

        elif (
            event.get("outcome") == "succeeded"
            and event.get("response_sha256") == parent.get("sha256")
            and event.get("response_bytes") == parent.get("bytes")
            and event.get("acquisition_method") == parent.get("acquisition_method")
            and event.get("acquisition_scope") == parent.get("acquisition_scope")
        ):
            successful_origins.append(datetime.fromisoformat(event["retrieved_at"].replace("Z", "+00:00")))

    if not successful_origins:
        return "локальный текст не имеет подтверждённого успешного получения байтов PDF-родителя"

    if datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00")) < min(successful_origins):
        return "локальный текст создан раньше подтверждённого получения PDF-родителя"

    return


def _reviewed_derivation_scope(
    artifact: dict[str, Any], parent: dict[str, Any], event: dict[str, Any], rights: dict[str, dict[str, Any]],
) -> str | None:
    """Подтвердить две точечные записи одной партии на момент создания локального TXT."""

    parent_right_id = reviewed.reviewed_storage_id(parent)
    child_right_id = reviewed.reviewed_storage_id(artifact, parent_sha256=parent["sha256"])
    parent_right = rights.get(parent_right_id)
    child_right = rights.get(child_right_id)

    if (
        parent_right is None or child_right is None or not reviewed.reviewed_origin_matches(parent, event)
        or artifact.get("rights_record_ids") != [child_right_id]
    ):
        return None

    scope = reviewed.reviewed_right_scope(parent, parent_right, parent_right_id)

    if scope is None or reviewed.reviewed_right_scope(artifact, child_right, child_right_id) != scope:
        return None

    created = datetime.fromisoformat(artifact["created_at"])

    if (
        not datetime.fromisoformat(event["retrieved_at"]) <= datetime.fromisoformat(parent_right["created_at"]) <= created
        or datetime.fromisoformat(child_right["created_at"]) != created
    ):
        return None

    for subject, right in ((parent, parent_right), (artifact, child_right)):
        if sha256_bytes(reviewed.reviewed_storage_evidence(subject, parent, event, scope)) != right["rights_evidence_sha256"]:
            return None

    return scope


def validate_parent_cycles(artifacts: dict[str, dict[str, Any]]) -> None:
    """Отклонить циклы в цепочках родительских артефактов."""

    by_artifact_id = {
        record["artifact_id"]: record
        for record in artifacts.values()
        if record.get("artifact_id")
    }

    for artifact_id in by_artifact_id:
        seen: set[str] = set()
        current = artifact_id

        while current:
            if current in seen:
                raise ManifestError(
                    f"artifacts: цикл parent_artifact_id около {current}"
                )

            seen.add(current)
            parent = by_artifact_id.get(current, {}).get("parent_artifact_id")
            current = parent


def _validate_reviewed_evidence_files(
    project_root: Path, artifacts: dict[str, dict[str, Any]], artifacts_by_id: dict[str, dict[str, Any]],
    retrieval_events: dict[str, dict[str, Any]], rights: dict[str, dict[str, Any]],
    blob_specs: dict[str, BlobSpec], payload_specs: dict[str, BlobSpec],
) -> None:
    """Сверить общие списки и индивидуальные свидетельства, в том числе до записи транзакции."""

    scopes = {}

    def read_evidence(digest: str, extension: str) -> bytes:
        """Прочитать ровно те байты, контрольная сумма которых указана в пакете."""

        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ManifestError("Некорректный SHA-256 свидетельства DEC-025")

        relative = f"{reviewed.EVIDENCE_DIRECTORY}/{digest}.{extension}"
        spec = blob_specs.get(relative)

        if spec is not None and spec.data is not None:
            data = spec.data

        else:
            path = resolve_data_path(project_root, relative)
            if not path.is_file():
                raise ManifestError(f"Отсутствует свидетельство DEC-025: {relative}")

            data = path.read_bytes()

        if sha256_bytes(data) != digest:
            raise ManifestError(f"Повреждено свидетельство DEC-025: {relative}")

        payload_specs[relative] = BlobSpec(digest, len(data))
        return data

    for right in rights.values():
        right_id = right["rights_record_id"]
        if not right_id.startswith(reviewed.RIGHT_PREFIXES):
            continue

        artifact = artifacts.get(right["scope_id"])
        if artifact is None:
            raise ManifestError("Свидетельство DEC-025 требует существующего точечного субъекта")

        child = right_id.startswith("right:reviewed-text:")
        parent = artifacts_by_id.get(artifact["parent_artifact_id"]) if child else artifact

        if (
            parent is None or parent["representation"] != "pdf" or parent["parent_artifact_id"] is not None
            or parent["acquisition_status"] != "recorded"
            or (child and not is_local_pdf_text_derivative(artifact, artifacts_by_id, retrieval_events, rights))
        ):
            raise ManifestError("Свидетельство DEC-025 требует исходный recorded PDF и достоверное происхождение")

        expected_id = reviewed.reviewed_storage_id(artifact, parent_sha256=parent["sha256"] if child else None)
        scope = reviewed.reviewed_right_scope(artifact, right, expected_id)
        if scope is None:
            raise ManifestError("У файла нет точечного условного права DEC-025")

        if scope not in scopes:
            scopes[scope] = reviewed.read_reviewed_scope(scope, read_evidence)

        approval, candidates, reviews = scopes[scope]
        candidate = candidates.get(parent["sha256"], {})
        event = retrieval_events.get(candidate.get("retrieval_id"))

        if (
            event is None or not any(item["retrieval_id"] == event["retrieval_id"] for item in artifact["retrievals"])
            or datetime.fromisoformat(right["created_at"]) < datetime.fromisoformat(approval["recorded_at"])
            or datetime.fromisoformat(right["created_at"]) < datetime.fromisoformat(event["retrieved_at"])
        ):
            raise ManifestError("У файла нет исторического события согласованной партии или нарушена хронология DEC-025")

        reviewed.validate_scope_member(parent, event, candidate, reviews[parent["sha256"]])
        evidence = read_evidence(right["rights_evidence_sha256"], "json")

        if evidence != reviewed.reviewed_storage_evidence(artifact, parent, event, scope):
            raise ManifestError("Содержимое свидетельства DEC-025 не подтверждает происхождение и байты файла")


def validate_artifact_payloads(
    project_root: Path,
    artifacts: dict[str, dict[str, Any]],
    blob_specs: dict[str, BlobSpec],
    retrieval_events: dict[str, dict[str, Any]],
    rights: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """Проверить файловые данные артефактов и событий получения."""

    owners_by_path: dict[str, str] = {}
    payload_specs: dict[str, BlobSpec] = {}
    artifacts_by_id = {
        row["artifact_id"]: row for row in artifacts.values() if row.get("artifact_id")
    }

    for artifact in artifacts.values():
        record_id = artifact["artifact_record_id"]
        artifact_id = artifact.get("artifact_id")
        digest = artifact.get("sha256")

        if artifact_id is not None and artifact_id != f"sha256:{digest}":
            raise ManifestError(
                f"artifacts: {record_id}: artifact_id не соответствует полю sha256"
            )

        path_value = artifact.get("path")

        if path_value is None:
            continue

        previous = owners_by_path.get(path_value)

        if previous is not None and previous != record_id:
            raise ManifestConflictError(
                f"artifacts: путь {path_value!r} назначен нескольким записям"
            )

        owners_by_path[path_value] = record_id
        artifact_spec = BlobSpec(artifact["sha256"], artifact["bytes"])
        payload_specs[path_value] = artifact_spec
        spec = blob_specs.get(path_value)

        if spec is None:
            _validate_artifact_file(project_root, artifact)

        elif spec != artifact_spec:
            raise ManifestError(
                f"artifacts: {record_id}: запланированные байты "
                "не совпадают с реестром"
            )

    for event in retrieval_events.values():
        path_value = event.get("response_path")

        if path_value is None:
            continue

        event_spec = BlobSpec(
            event["response_sha256"],
            event["response_bytes"],
        )
        previous_spec = payload_specs.get(path_value)

        if previous_spec is not None and previous_spec != event_spec:
            raise ManifestConflictError(
                f"retrieval_events: путь {path_value!r} связан "
                "с разными байтами"
            )

        payload_specs[path_value] = event_spec
        planned_spec = blob_specs.get(path_value)

        if planned_spec is None:
            _validate_retrieval_file(project_root, event)

        elif planned_spec != event_spec:
            raise ManifestError(
                f"retrieval_events: {event['retrieval_id']}: "
                "запланированные байты не совпадают с событием"
            )

    _validate_reviewed_evidence_files(
        project_root, artifacts, artifacts_by_id, retrieval_events, rights, blob_specs, payload_specs,
    )

    # У свидетельства нет карточки артефакта. Путь восстанавливается по SHA-256 в основании.
    for right in rights.values():
        if right["rights_record_id"].startswith("right:journal-batch:"):
            evidence_directory = "journal_registration"

        elif right["rights_record_id"].startswith("right:derived-text:"):
            child = artifacts.get(right["scope_id"])

            if (
                right["scope_type"] != "artifact"
                or right["operation"] != "storage"
                or right["basis_type"] != "lawful_access_research_assumption"
                or child is None
                or not is_local_pdf_text_derivative(child, artifacts_by_id, retrieval_events)
            ):
                raise ManifestError("Свидетельство TXT требует точечного основания хранения производного текста")

            evidence_directory = "derived_text_registration"

        else:
            continue

        digest = right["rights_evidence_sha256"]
        path_value = f"data/raw/{evidence_directory}/evidence/{digest}.json"

        if path_value in payload_specs:
            if payload_specs[path_value].sha256 != digest:
                raise ManifestError("Путь свидетельства партии занят другими байтами")

            continue

        spec = blob_specs.get(path_value)

        if spec is not None:
            if spec.sha256 != digest:
                raise ManifestError("SHA свидетельства партии не совпадает с основанием")

        else:
            target = resolve_data_path(project_root, path_value)

            if not target.is_file():
                raise ManifestError(f"Отсутствует свидетельство партии: {path_value}")

            spec = BlobSpec(digest, target.stat().st_size)

            if not _file_matches(target, spec):
                raise ManifestError(f"Повреждено свидетельство партии: {path_value}")

        payload_specs[path_value] = spec

    for path_value in blob_specs:
        if path_value not in payload_specs:
            raise ManifestError(
                f"blob {path_value} не связан ни с артефактом, "
                "ни с событием получения или свидетельством основания партии"
            )

    state = {"new": 0, "unchanged": 0}

    for path_value, spec in blob_specs.items():
        target = resolve_data_path(project_root, path_value)

        if not target.exists():
            state["new"] += 1

        elif _file_matches(target, spec):
            state["unchanged"] += 1

        else:
            raise ManifestConflictError(
                f"Путь {path_value} уже занят другими байтами"
            )

    return state


def write_blobs(
    project_root: Path,
    blobs: list[PlannedBlob],
    *,
    created_paths: list[Path],
) -> tuple[int, int]:
    """Записать новые файлы и вернуть число созданных и уже существовавших."""

    unique: dict[str, PlannedBlob] = {}

    for blob in blobs:
        actual_sha = sha256_bytes(blob.data)

        if actual_sha != blob.sha256:
            raise ManifestError(
                f"blob {blob.relative_path}: заявлен SHA-256 "
                f"{blob.sha256}, "
                f"получен {actual_sha}"
            )

        previous = unique.get(blob.relative_path)

        if previous is not None and (
            previous.sha256 != blob.sha256 or previous.data != blob.data
        ):
            raise ManifestConflictError(
                f"Два разных blob претендуют на путь {blob.relative_path}"
            )

        unique[blob.relative_path] = blob

    written = unchanged = 0

    for blob in unique.values():
        target = resolve_data_path(project_root, blob.relative_path)

        if target.exists():
            existing_spec = BlobSpec(blob.sha256, len(blob.data))

            if not _file_matches(target, existing_spec):
                raise ManifestConflictError(
                    f"Путь {blob.relative_path} занят другими байтами"
                )

            unchanged += 1
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            dir=target.parent,
        )

        try:
            with os.fdopen(file_descriptor, "wb") as stream:
                stream.write(blob.data)
                stream.flush()
                os.fsync(stream.fileno())

            try:
                # link сохраняет чужой файл, если он появился после проверки target.exists().
                os.link(temporary_name, target)

            except FileExistsError as exception:
                if not _file_matches(
                    target, BlobSpec(blob.sha256, len(blob.data))
                ):
                    raise ManifestConflictError(
                        f"Путь {blob.relative_path} конкурентно занят "
                        "другими байтами"
                    ) from exception

                unchanged += 1
                continue

        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)

        written += 1
        created_paths.append(target)

    return written, unchanged


def remove_new_blobs(paths: list[Path]) -> None:
    """Удалить файлы, созданные при записи партии до ошибки."""

    cleanup_errors: list[str] = []

    for path in paths:
        try:
            path.unlink(missing_ok=True)

        except OSError as exception:
            cleanup_errors.append(f"{path}: {exception}")

    if cleanup_errors:
        raise ManifestError(
            "Не удалось удалить blob-файлы незавершённой записи:\n"
            + "\n".join(cleanup_errors)
        )


def _file_matches(path: Path, spec: BlobSpec) -> bool:
    """Проверить тип, размер и SHA-256 существующего файла."""

    return (
        path.is_file() and
        path.stat().st_size == spec.size and
        sha256_file(path) == spec.sha256
    )


def resolve_data_path(project_root: Path, relative_path: str) -> Path:
    """Разрешить относительный путь и запретить выход за каталог data/."""

    relative = Path(relative_path)

    if relative.is_absolute():
        raise ManifestError(
            f"Путь артефакта должен быть относительным: {relative_path}"
        )

    resolved = (project_root / relative).resolve()
    data_root = (project_root / "data").resolve()

    if not resolved.is_relative_to(data_root):
        raise ManifestError(f"Путь артефакта выходит за data/: {relative_path}")

    return resolved


def _validate_artifact_file(project_root: Path, artifact: dict[str, Any]) -> None:
    """Сверить зарегистрированный артефакт с локальным файлом."""

    path_value = artifact.get("path")

    if path_value is None:
        return

    path = resolve_data_path(project_root, path_value)
    record_id = artifact["artifact_record_id"]

    if not path.is_file():
        raise ManifestError(
            f"artifacts: {record_id}: файл не найден: {path_value}"
        )

    actual_size = path.stat().st_size

    if actual_size != artifact["bytes"]:
        raise ManifestError(
            f"artifacts: {record_id}: размер {actual_size}, "
            f"в реестре {artifact['bytes']}"
        )

    actual_sha = sha256_file(path)

    if actual_sha != artifact["sha256"]:
        raise ManifestError(
            f"artifacts: {record_id}: SHA-256 файла не совпадает с реестром"
        )

    if artifact["artifact_id"] != f"sha256:{actual_sha}":
        raise ManifestError(
            f"artifacts: {record_id}: artifact_id не соответствует SHA-256"
        )


def _validate_retrieval_file(project_root: Path, event: dict[str, Any]) -> None:
    """Сверить тело HTTP-ответа с неизменяемым событием получения."""

    path_value = event.get("response_path")

    if path_value is None:
        return

    path = resolve_data_path(project_root, path_value)
    retrieval_id = event["retrieval_id"]

    if not path.is_file():
        raise ManifestError(
            f"retrieval_events: {retrieval_id}: файл не найден: {path_value}"
        )

    actual_size = path.stat().st_size

    if actual_size != event["response_bytes"]:
        raise ManifestError(
            f"retrieval_events: {retrieval_id}: размер {actual_size}, "
            f"в журнале {event['response_bytes']}"
        )

    if sha256_file(path) != event["response_sha256"]:
        raise ManifestError(
            f"retrieval_events: {retrieval_id}: SHA-256 файла "
            "не совпадает с журналом"
        )
