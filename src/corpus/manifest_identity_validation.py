"""Проверка идентификаторов работ, их псевдонимов и истории конфликтов."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .identity import canonicalize_url, normalize_doi
from .manifest_types import ManifestError


def _alias_identity(alias: dict[str, Any]) -> str:
    """Вернуть псевдоним в формате поля work_aliases карточки."""

    alias_type = alias["alias_type"]
    value = alias["alias_value"]

    if alias_type == "doi":
        normalized = normalize_doi(value)

        if normalized is None or normalized != value:
            raise ManifestError(
                f"work_aliases: DOI {value!r} не нормализован"
            )

        return f"doi:{normalized}"

    if alias_type == "canonical_url":
        normalized_url = canonicalize_url(value)

        if normalized_url != value:
            raise ManifestError(
                f"work_aliases: URL {value!r} не канонизирован"
            )

        return f"url:{normalized_url}"

    return f"{alias_type}:{value}"


def validate_work_alias_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
) -> None:
    """Сверить псевдонимы с карточками работ, событиями получения и историей замен."""

    works = records["works"]
    retrievals = records["retrieval_events"]
    alias_owners: dict[str, str] = {}
    successors: dict[str, str] = {}

    for alias in records["work_aliases"].values():
        work_id = alias["work_id"]
        work = works.get(work_id)

        if work is None:
            errors.append(
                f"work_aliases: псевдоним ссылается на отсутствующий "
                f"work_id {work_id!r}"
            )

            continue

        retrieval_id = alias.get("source_retrieval_id")

        if retrieval_id and retrieval_id not in retrievals:
            errors.append(
                f"work_aliases: неизвестный source_retrieval_id "
                f"{retrieval_id!r}"
            )

        try:
            identity = _alias_identity(alias)

        except ManifestError as exception:
            errors.append(str(exception))
            continue

        if identity not in work.get("work_aliases", []):
            errors.append(
                f"work_aliases: {identity!r} не материализован в работе "
                f"{work_id!r}"
            )

        previous_owner = alias_owners.get(identity)

        if previous_owner and previous_owner != work_id:
            errors.append(
                f"work_aliases: {identity!r} принадлежит двум работам"
            )

        alias_owners[identity] = work_id
        previous_id = alias.get("supersedes_alias_record_id")

        if not previous_id:
            continue

        previous = records["work_aliases"].get(previous_id)

        if previous is None:
            errors.append(
                f"work_aliases: {alias['alias_record_id']} заменяет "
                f"неизвестную запись {previous_id!r}"
            )
            continue

        comparable = ("work_id", "alias_type", "alias_value")

        if any(alias[field] != previous[field] for field in comparable):
            errors.append(
                f"work_aliases: {alias['alias_record_id']} заменяет "
                "псевдоним другой работы или другого значения"
            )

        alias_created = datetime.fromisoformat(
            alias["created_at"].replace("Z", "+00:00")
        )
        previous_created = datetime.fromisoformat(
            previous["created_at"].replace("Z", "+00:00")
        )

        if alias_created <= previous_created:
            errors.append(
                f"work_aliases: {alias['alias_record_id']} должен быть "
                "создан позже заменяемой записи"
            )

        if previous_id in successors:
            errors.append(
                f"work_aliases: {previous_id!r} имеет два преемника"
            )

        successors[previous_id] = alias["alias_record_id"]

    for work_id, work in works.items():
        normalized_doi = normalize_doi(work.get("doi"))

        if work.get("doi") is not None and normalized_doi != work["doi"]:
            errors.append(f"works: DOI работы {work_id!r} не нормализован")

        if normalized_doi is None or work_id == f"doi:{normalized_doi}":
            continue

        expected_alias = f"doi:{normalized_doi}"

        if alias_owners.get(expected_alias) != work_id:
            errors.append(
                f"works: поздний DOI работы {work_id!r} не подтверждён "
                "записью work_aliases"
            )


def validate_identity_conflict_relations(
    records: dict[str, dict[str, dict[str, Any]]],
    errors: list[str],
) -> None:
    """Сверить спорные значения полей и принятые решения с текущими карточками."""

    works = records["works"]
    retrieval_ids = set(records["retrieval_events"])
    conflicts = list(records["identity_conflicts"].values())

    def conflict_key(conflict: dict[str, Any]) -> tuple[str, str, str, str]:
        """Связать решение с работой, полем и парой спорных значений."""

        return (
            conflict["work_id"],
            conflict["field"],
            conflict["existing_value"],
            conflict["candidate_value"],
        )

    resolutions_by_key: dict[
        tuple[str, str, str, str],
        list[dict[str, Any]],
    ] = {}

    for conflict in conflicts:
        if conflict["status"] != "pending":
            resolutions_by_key.setdefault(conflict_key(conflict), []).append(
                conflict
            )

    for key, resolutions in resolutions_by_key.items():
        if len(resolutions) > 1:
            errors.append(
                "identity_conflicts: конфликт "
                f"{key!r} имеет несколько решений"
            )

    for conflict in conflicts:
        work = works.get(conflict["work_id"])

        if work is None:
            errors.append(
                f"identity_conflicts: неизвестный work_id "
                f"{conflict['work_id']!r}"
            )
            continue

        for retrieval_id in conflict["source_retrieval_ids"]:
            if retrieval_id not in retrieval_ids:
                errors.append(
                    f"identity_conflicts: неизвестный source_retrieval_id "
                    f"{retrieval_id!r}"
                )

        field = conflict["field"]
        current_value = work.get(field)

        if conflict["status"] == "pending":
            pending_created = datetime.fromisoformat(
                conflict["created_at"].replace("Z", "+00:00")
            )
            later_resolutions = [
                resolution
                for resolution in resolutions_by_key.get(
                    conflict_key(conflict),
                    [],
                )
                if datetime.fromisoformat(
                    resolution["created_at"].replace("Z", "+00:00")
                ) > pending_created
            ]

            if later_resolutions:
                continue

            if work["eligibility_status"] != "quarantined":
                errors.append(
                    f"identity_conflicts: работа {work['work_id']!r} "
                    "с открытым конфликтом не помещена в карантин"
                )

            if str(current_value) != conflict["existing_value"]:
                errors.append(
                    f"identity_conflicts: прежнее значение поля {field!r} "
                    "не сохранено в текущем снимке"
                )

        elif conflict["status"] == "resolved_keep_current":
            if str(current_value) != conflict["existing_value"]:
                errors.append(
                    f"identity_conflicts: решение сохранить поле {field!r} "
                    "не отражено в работе"
                )

        elif str(current_value) != conflict["candidate_value"]:
            errors.append(
                f"identity_conflicts: решение заменить поле {field!r} "
                "не отражено в работе"
            )


def validate_work_identity_uniqueness(
    works: dict[str, dict[str, Any]],
    errors: list[str],
) -> None:
    """Проверить уникальность идентификаторов и связи дублей работ."""

    for field_name in ("doi", "edn", "canonical_url"):
        owners: dict[str, str] = {}

        for work_id, work in works.items():
            value = work.get(field_name)

            if not value:
                continue

            normalized = str(value).casefold()
            previous = owners.get(normalized)

            if previous and previous != work_id:
                errors.append(
                    f"works: {field_name}={value!r} принадлежит одновременно "
                    f"{previous!r} "
                    f"и {work_id!r}"
                )

            owners[normalized] = work_id

    identity_owners = {work_id: work_id for work_id in works}
    duplicate_graph: dict[str, str] = {}

    for work_id, work in works.items():
        for alias in work.get("work_aliases", []):
            owner = identity_owners.get(alias)

            if owner and owner != work_id:
                errors.append(
                    f"works: псевдоним {alias!r} принадлежит "
                    f"одновременно {owner!r} "
                    f"и {work_id!r}"
                )

            identity_owners[alias] = work_id

        duplicate_of = work.get("duplicate_of_work_id")

        if not duplicate_of:
            continue

        if duplicate_of == work_id:
            errors.append(
                f"works: {work_id!r} не может быть дубликатом самого себя"
            )

        elif duplicate_of not in works:
            errors.append(
                f"works: {work_id!r} ссылается на отсутствующий "
                "duplicate_of_work_id "
                f"{duplicate_of!r}"
            )

        else:
            duplicate_graph[work_id] = duplicate_of

    for start in duplicate_graph:
        seen: set[str] = set()
        current: str | None = start

        while current in duplicate_graph:
            if current in seen:
                errors.append(f"works: цикл duplicate_of_work_id около {current!r}")
                break

            seen.add(current)
            current = duplicate_graph[current]
