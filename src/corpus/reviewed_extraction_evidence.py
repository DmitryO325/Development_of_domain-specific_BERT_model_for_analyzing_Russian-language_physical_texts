"""Привязка решения DEC-025 к списку PDF, исходному HTTP-ответу и байтам текста."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from . import manifest_rights
from .manifest_io import object_without_duplicate_keys, records_bytes
from .manifest_types import ManifestError

EVIDENCE_DIRECTORY = "data/raw/reviewed_pdf_registration/evidence"
RIGHT_PREFIXES = ("right:reviewed-pdf:", "right:reviewed-text:")
SCOPE_CONDITION = "Закрытое извлечение из PDF по списку sha256:"
REVIEWED_SOURCES = {"S02_JETP_LETTERS_RU", "S04_JETP_RU", "S05_IOFFE_FTT_RU"}
APPROVED_SCOPE_HASHES = frozenset({
    "d3bcea14145767607409ab7a9e1687463e3d12e8757fd7fe4eab13406503cd53",
    "22564aa8094d63fc687025747d465f782f1d45203db9b7f9077d3be0d2a42e75",
    "dc7229f177923036894e55ed1041fd1df6afdd6811aa434b83cf9ae86adddea9",
    "9604f4e0f58859197732ebbde59d3ff42129530d21c111f314f7450278da9e22",
    "8a8c63e0bd00154b4ce78094b54bd7c503ba406e8cffd679bb7c98e2c37adaa0",
    "b65c0c19912e9c0cbbb98351322367c346c7ff0520c35e383317fd920017bbe7",
    "8a171f9c81411bb3d94a6c698a5e888746582b0b9748488370a9ec2a9a82ec3d",
    "dd38746f1f3998e40e3018e5903f00b4cca8bc7809670af4cd1aa938f39434c1",
    "bb630801aac0ee3c15c8604624e083038f0da2629de9bec320daea754156d218",
    "2c77763a1dc0a0786d1f5e75b6bc5d8dc3774582a717ae9378a131f22478ec51",
    "264e3e3884622ada2bb9454485715097d9a5e6d2f107be46ec9498945a77bd12",
})
LIMITS = {
    "new_downloads", "work_eligibility_promotion", "qa_promotion", "model_evaluation",
    "ml_training", "redistribution", "checkpoint_release",
}


class ReviewedStorageRights:
    """Поиск действующих оснований и выполненных условий для конкретного PDF или TXT."""

    def __init__(self, rights: dict[str, dict[str, Any]], fulfilments: dict[str, dict[str, Any]]) -> None:
        """Разложить записи по области применения и по идентификатору права."""

        self.by_scope: dict[str, dict[str, dict[str, Any]]] = {}
        self.by_right: dict[str, dict[str, dict[str, Any]]] = {}

        for right_id, right in rights.items():
            if right["operation"] in {"acquisition", "storage"}:
                self.by_scope.setdefault(right["scope_id"], {})[right_id] = right

        for fulfilment_id, fulfilment in fulfilments.items():
            self.by_right.setdefault(fulfilment["rights_record_id"], {})[fulfilment_id] = fulfilment

    def permits(self, artifact: dict[str, Any], work: dict[str, Any], right_id: str, at: datetime) -> bool:
        """Проверить узкое основание и остальные применимые ограничения с учётом даты."""

        subjects = {
            artifact["artifact_record_id"], artifact["artifact_id"], work["work_id"], work["journal_id"],
            work["source_id"], work["source_group_id"], *work.get("work_aliases", []),
        }
        relevant = {
            key: row for subject in subjects for key, row in self.by_scope.get(subject, {}).items()
            if manifest_rights.rights_apply(row, work, artifact)
            and (row["operation"] == "storage" or artifact["representation"] == "pdf")
            and manifest_rights.right_matches_operation_context(row, artifact, row["operation"])
        }
        available = manifest_rights.rights_active_at(relevant, at, known_at=at)

        return any(row["rights_record_id"] == right_id for row in available) and all(
            manifest_rights.right_permits_at(
                row, self.by_right.get(row["rights_record_id"], {}), work, artifact, at=at, known_at=at,
            ) for row in available
        )


def reviewed_storage_id(artifact: dict[str, Any], *, parent_sha256: str | None = None) -> str:
    """Вернуть идентификатор права конкретного PDF или его производного текста."""

    if parent_sha256 is None:
        return f"right:reviewed-pdf:{artifact['sha256']}:storage"

    return f"right:reviewed-text:{parent_sha256}:{artifact['sha256']}:storage"


def reviewed_storage_condition(scope_sha256: str) -> str:
    """Указать контрольную сумму согласия, которое закрепляет состав партии."""

    if not re.fullmatch(r"[0-9a-f]{64}", scope_sha256):
        raise ValueError("Для списка согласования нужен SHA-256")

    return f"{SCOPE_CONDITION}{scope_sha256}."


def reviewed_right_scope(artifact: dict[str, Any], right: dict[str, Any], right_id: str) -> str | None:
    """Извлечь SHA согласия только из точечного условного права хранения."""

    if (
        right.get("rights_record_id") != right_id or right_id not in artifact.get("rights_record_ids", [])
        or right.get("scope_type") != "artifact" or right.get("scope_id") != artifact["artifact_record_id"]
        or right.get("operation") != "storage" or right.get("status") != "conditional"
        or right.get("basis_type") != "lawful_access_research_assumption"
        or right.get("effective_from", right["created_at"]) != right["created_at"]
    ):
        return None

    conditions = [value for value in right["rights_conditions"] if value.startswith(SCOPE_CONDITION)]

    if len(conditions) != 1 or not conditions[0].endswith("."):
        return None

    digest = conditions[0][len(SCOPE_CONDITION):-1]
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else None


def reviewed_storage_evidence(
    artifact: dict[str, Any], parent: dict[str, Any], event: dict[str, Any], scope_sha256: str,
) -> bytes:
    """Сформировать воспроизводимое свидетельство по неизменяемым полям реестров."""

    evidence = {
        "format_version": "reviewed-pdf-storage-evidence-v1",
        "decision_id": "DEC-025",
        "policy_id": "DEC-012",
        "approval_sha256": scope_sha256,
        "work_id": parent["work_id"],
        "pdf_artifact_record_id": parent["artifact_record_id"],
        "pdf_sha256": parent["sha256"],
        "pdf_bytes": parent["bytes"],
        "pdf_path": parent["path"],
        "retrieval_id": event["retrieval_id"],
        "response_metadata_sha256": event["response_metadata_sha256"],
        "retrieved_at": event["retrieved_at"],
    }

    if artifact.get("parent_artifact_id") is not None:
        evidence.update(
            format_version="reviewed-text-storage-evidence-v1",
            child_artifact_record_id=artifact["artifact_record_id"], child_sha256=artifact["sha256"],
            child_bytes=artifact["bytes"], child_path=artifact["path"],
            extraction_version=artifact["extraction_version"], extraction_method=artifact["extraction_method"],
        )

    return records_bytes([evidence])


def reviewed_origin_matches(parent: dict[str, Any], event: dict[str, Any]) -> bool:
    """Сопоставить исторический HTTP 200 с точными байтами и контекстом PDF."""

    return (
        event.get("outcome") == "recorded" and event.get("http_status") == 200
        and event.get("response_sha256") == parent["sha256"] and event.get("response_bytes") == parent["bytes"]
        and event.get("response_path") == parent["path"] and event.get("request_context_type") == "artifact"
        and event.get("request_context_id") == parent["artifact_record_id"]
        and event.get("acquisition_method") == parent["acquisition_method"]
        and event.get("acquisition_scope") == parent["acquisition_scope"]
    )


def _read_object(payload: bytes) -> dict[str, Any]:
    """Прочитать JSON-объект свидетельства и отклонить повторяющиеся поля."""

    try:
        value = json.loads(payload, object_pairs_hook=object_without_duplicate_keys)

    except (UnicodeDecodeError, ValueError) as exception:
        raise ManifestError("Повреждён JSON свидетельства DEC-025") from exception

    if not isinstance(value, dict):
        raise ManifestError("В свидетельстве DEC-025 ожидался JSON-объект")

    return value


def _scope_index(payload: bytes) -> dict[str, dict[str, Any]]:
    """Проиндексировать подписанный JSONL по SHA-256 без потери повторных строк."""

    index: dict[str, dict[str, Any]] = {}
    works: set[str] = set()

    for line in payload.splitlines():
        record = _read_object(line)
        digest = record.get("pdf_sha256")
        work_id = record.get("work_id")

        if (
            not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or digest in index
            or not isinstance(work_id, str) or not work_id or work_id in works
        ):
            raise ManifestError("Список DEC-025 содержит повторную работу либо неверный SHA-256 PDF")

        index[digest] = record
        works.add(work_id)

    return index


def _scope_time(value: object) -> datetime:
    """Прочитать дату из свидетельства с обязательным часовым поясом."""

    try:
        timestamp = datetime.fromisoformat(value if isinstance(value, str) else "")
    except ValueError as exception:
        raise ManifestError("Неверная дата свидетельства DEC-025") from exception

    if timestamp.utcoffset() is None:
        raise ManifestError("В дате свидетельства DEC-025 отсутствует часовой пояс")

    return timestamp


def _validate_candidate_review(candidate: dict[str, Any], review: dict[str, Any]) -> None:
    """Проверить публикацию ссылок, маршрут и условия получения карточки и PDF."""

    for kind, route in (("article_card", "article"), ("pdf", "pdf")):
        endpoint = review.get(kind)
        if (
            not isinstance(endpoint, dict) or endpoint.get("public_route") != route
            or endpoint.get("http_status") != 200 or not endpoint.get("requested_url")
            or endpoint.get("requested_url") != endpoint.get("final_url")
            or endpoint.get("robots_can_fetch") is not True
            or endpoint.get("body_metadata_and_registry_agree") is not True
            or endpoint.get("observed_completion_gaps_meet_minimum") is not True
        ):
            raise ManifestError("Не подтверждён опубликованный HTTP-маршрут карточки или PDF")

    pdf = review["pdf"]
    fields = {
        "artifact_record_id": "pdf_artifact_record_id", "canonical_path": "pdf_path",
        "retrieval_id": "retrieval_id", "verified_bytes": "pdf_bytes", "body_sha256": "pdf_sha256",
    }

    if (
        not review.get("published_pdf_links_on_card") or not review.get("published_prior_issue_link_to_card")
        or review.get("work_id") != candidate["work_id"]
        or review.get("source_group_id") != candidate.get("source_group_id")
        or any(key not in pdf or pdf[key] != candidate.get(field) for key, field in fields.items())
    ):
        raise ManifestError("Сведения о PDF или ссылки оглавления и карточки расходятся с проверкой")


def read_reviewed_scope(
    scope_sha256: str, read_evidence: Callable[[str, str], bytes],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Проверить связанные контрольными суммами согласие, список PDF и проверку HTTP."""

    if scope_sha256 not in APPROVED_SCOPE_HASHES:
        raise ManifestError("SHA-256 согласования не входит в утверждённую партию DEC-025")

    approval = _read_object(read_evidence(scope_sha256, "json"))
    expected = {
        "format_version": "journal-derived-text-scope-approval-v2", "decision_id": "DEC-025",
        "policy_id": "DEC-012", "approved_by": "user",
        "basis_type": "lawful_access_research_assumption",
        "scope": "closed_noncommercial_local_extraction_and_derived_text_storage",
    }

    limits = approval.get("limits", {})
    if (
        approval.get("approved") is not True or any(approval.get(key) != value for key, value in expected.items())
        or not isinstance(limits, dict) or set(limits) != LIMITS or any(value is not False for value in limits.values())
        or _scope_time(approval.get("recorded_at")) > datetime.now(UTC)
    ):
        raise ManifestError("Свидетельство не подтверждает согласие DEC-025 на закрытое извлечение")

    candidates = _scope_index(read_evidence(approval.get("candidate_sha256", ""), "jsonl"))
    reviews = _scope_index(read_evidence(approval.get("http_review_sha256", ""), "jsonl"))
    source_review = _read_object(read_evidence(approval.get("source_review_sha256", ""), "json"))
    sources = source_review.get("sources")

    if (
        not candidates or type(approval.get("candidate_count")) is not int
        or len(candidates) != approval["candidate_count"] or candidates.keys() != reviews.keys()
        or source_review.get("policy") != "DEC-012" or not isinstance(sources, list)
        or _scope_time(source_review.get("reviewed_at")) > _scope_time(approval.get("recorded_at"))
    ):
        raise ManifestError("Состав согласованного списка DEC-025 не подтверждён проверкой HTTP")

    reviewed = {row.get("source") for row in sources if isinstance(row, dict)}
    if any(row.get("source_id") not in (reviewed & REVIEWED_SOURCES) for row in candidates.values()):
        raise ManifestError("Журнал PDF не входит в проверенные источники DEC-025")

    for digest, candidate in candidates.items():
        _validate_candidate_review(candidate, reviews[digest])

    return approval, candidates, reviews


def validate_scope_member(
    parent: dict[str, Any], event: dict[str, Any], candidate: dict[str, Any], review: dict[str, Any],
) -> None:
    """Сверить строку согласованной партии с карточкой PDF и исходным событием."""

    fields = {
        "work_id": parent["work_id"], "pdf_sha256": parent["sha256"],
        "pdf_artifact_record_id": parent["artifact_record_id"], "pdf_path": parent["path"],
        "retrieval_id": event["retrieval_id"], "pdf_bytes": parent["bytes"],
    }
    http = review.get("pdf")
    expected_http = {
        "artifact_record_id": parent["artifact_record_id"], "canonical_path": parent["path"],
        "body_sha256": parent["sha256"], "verified_bytes": parent["bytes"], "http_status": 200,
        "retrieval_id": event["retrieval_id"], "response_metadata_sha256": event["response_metadata_sha256"],
        "requested_url": event["requested_url"], "final_url": event["final_url"],
        "retrieved_at": event["retrieved_at"],
    }

    if (
        any(candidate.get(key) != value for key, value in fields.items())
        or review.get("work_id") != parent["work_id"] or not isinstance(http, dict)
        or any(http.get(key) != value for key, value in expected_http.items())
        or not reviewed_origin_matches(parent, event)
    ):
        raise ManifestError("PDF или исторический HTTP-ответ отсутствует в согласованной партии DEC-025")
