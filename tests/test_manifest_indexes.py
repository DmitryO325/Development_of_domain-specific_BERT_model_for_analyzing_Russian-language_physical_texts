"""Эквивалентность временных индексов прежним линейным поискам в реестрах."""

from __future__ import annotations

import copy
import unittest
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime
from typing import Any
from unittest import mock

from src.corpus import manifest_indexes, manifest_relations, manifest_rights, manifests
from src.corpus.manifest_indexes import (
    active_decisions_by_key,
    active_decisions_by_subject,
    retrievals_by_work,
)
from tests import test_manifest_store as fixtures


class _LinearDecisions:
    """Выполнять прежнюю фильтрацию заново при каждом запросе без индекса."""

    def __init__(
        self, records: dict[str, dict[str, Any]], excluded: set[str], *, by_subject: bool,
    ) -> None:
        """Запомнить живой словарь и неизменный набор ранее заменённых решений."""

        self.records = records
        self.excluded = set(excluded)
        self.by_subject = by_subject

    def get(self, key: Any, default: Any = None) -> Any:
        """Повторить исходный линейный поиск с сохранением всех совпадений."""

        matching = []

        for identifier, record in self.records.items():
            record_key = (
                (record["subject_type"], record["subject_id"], record["operation"])
                if self.by_subject else record["decision_key"]
            )

            if identifier not in self.excluded and record_key == key:
                matching.append(record)

        return matching if matching else default

    def setdefault(self, key: Any, default: Any = None) -> list[dict[str, Any]]:
        """Не хранить индекс: добавление уже сделано в исходный словарь решений."""

        return []

    def __contains__(self, key: Any) -> bool:
        """Повторить прежний any по полному списку активных решений."""

        return bool(self.get(key))


class _LinearRetrievals:
    """Сохранять исходный поиск событий для каждой отдельной работы."""

    def __init__(self, events: dict[str, dict[str, Any]]) -> None:
        """Запомнить события без предварительной группировки."""

        self.events = events

    def get(self, key: str, default: Any = None) -> Any:
        """Отбирать по контексту работы и сортировать идентификаторы как прежде."""

        matching = sorted(
            identifier for identifier, event in self.events.items()
            if event["request_context_type"] == "work" and event["request_context_id"] == key
        )

        return matching if matching else default


class _LinearHistory:
    """Передавать историческому валидатору всю таблицу, как до добавления индекса."""

    def __init__(self, records: dict[str, dict[str, Any]], subject_field: str, previous_field: str) -> None:
        """Сохранить таблицу для сравнения с полным линейным поиском."""

        self.records = records

    def select(self, subjects: set[str]) -> dict[str, dict[str, Any]]:
        """Оставить фильтрацию области штатной функции проверки."""

        return self.records


def _linear_keys(records: dict[str, dict[str, Any]], excluded: set[str]) -> _LinearDecisions:
    """Подставить линейный поиск по ключу решения."""

    return _LinearDecisions(records, excluded, by_subject=False)


def _linear_subjects(records: dict[str, dict[str, Any]], excluded: set[str]) -> _LinearDecisions:
    """Подставить линейный поиск по субъекту и операции."""

    return _LinearDecisions(records, excluded, by_subject=True)


@contextmanager
def _linear_indexes() -> Generator[None, None, None]:
    """Заменить только способ поиска, сохранив все производственные проверки."""

    with mock.patch.multiple(
        manifest_indexes, active_decisions_by_key=_linear_keys,
        active_decisions_by_subject=_linear_subjects, retrievals_by_work=_LinearRetrievals,
        HistoricalRecordsBySubject=_LinearHistory,
    ):
        yield


class HistoricalIndexTests(unittest.TestCase):
    """Проверить даты и межобластные замены до фильтрации нужного субъекта."""

    def test_later_cross_scope_right_hides_earlier_chain_only_when_known(self) -> None:
        """Учесть позднюю регистрацию и более раннее начало действия заменяющего права."""

        early = "2026-01-01T10:00:00+00:00"
        later = "2026-01-02T10:00:00+00:00"
        records = {
            "first": {"scope_id": "pdf", "created_at": early},
            "second": {"scope_id": "pdf", "created_at": early, "supersedes_rights_record_id": "first"},
            "third": {
                "scope_id": "other", "effective_from": early, "created_at": later,
                "supersedes_rights_record_id": "second",
            },
            "unrelated": {"scope_id": "elsewhere", "created_at": early},
            "unrelated_replacement": {
                "scope_id": "elsewhere", "created_at": later, "supersedes_rights_record_id": "unrelated",
            },
        }
        index = manifest_indexes.HistoricalRecordsBySubject(records, "scope_id", "supersedes_rights_record_id")
        selected = index.select({"pdf"})
        self.assertEqual(list(selected), ["first", "second", "third"])
        self.assertEqual(index.select(set()), {})
        self.assertEqual(list(index.select({"other"})), ["first", "second", "third"])

        for cutoff, expected in ((early, [records["second"]]), (later, [])):
            for scope in (records, selected):
                active = manifest_rights.rights_active_at(
                    scope, datetime.fromisoformat(early), known_at=datetime.fromisoformat(cutoff),
                )
                self.assertEqual([row for row in active if row["scope_id"] == "pdf"], expected)

    def test_revocation_remains_effective_across_rights(self) -> None:
        """Сохранить отзыв условия, даже если его связали с другим правом."""

        early = "2026-01-01T10:00:00+00:00"
        later = "2026-01-02T10:00:00+00:00"
        original = {"rights_record_id": "one", "status": "satisfied", "created_at": early, "satisfied_at": early}
        records = {
            "initial": original,
            "revoked": {**original, "rights_record_id": "two", "status": "revoked", "created_at": later,
                        "supersedes_fulfilment_id": "initial"},
            "unrelated": {**original, "rights_record_id": "elsewhere"},
        }
        index = manifest_indexes.HistoricalRecordsBySubject(records, "rights_record_id", "supersedes_fulfilment_id")
        selected = index.select({"one"})
        self.assertEqual(list(selected), ["initial", "revoked"])

        for cutoff, expected in ((early, [original]), (later, [])):
            for scope in (records, selected):
                active = manifest_rights.active_condition_fulfilments(
                    scope, at=datetime.fromisoformat(early), known_at=datetime.fromisoformat(cutoff),
                )
                self.assertEqual([row for row in active if row["rights_record_id"] == "one"], expected)

    def test_http_event_keeps_backdated_replacement_and_missing_right_error(self) -> None:
        """Сверить полный и индексный проход по HTTP-событию при поздней смене области."""

        fixture = fixtures.ManifestStoreTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.store.commit(fixture.plan())
        original = {
            kind: {row[manifests.PRIMARY_FIELDS[kind]]: row for row in fixture.store.records(kind)}
            for kind in manifests.REGISTRY_FILES
        }

        for variant in ("original", "backdated", "missing"):
            with self.subTest(variant=variant):
                records = copy.deepcopy(original)
                acquisition = records["rights"]["right-acquisition"]
                if variant == "backdated":
                    records["rights"]["right-successor"] = {
                        **acquisition, "rights_record_id": "right-successor", "scope_id": "different-source",
                        "effective_from": acquisition["created_at"], "created_at": "2026-08-29T12:00:00+03:00",
                        "supersedes_rights_record_id": acquisition["rights_record_id"],
                    }
                    for decision in records["operation_decisions"].values():
                        decision["knowledge_cutoff_at"] = "2026-08-30T12:00:00+03:00"
                elif variant == "missing":
                    for event in records["retrieval_events"].values():
                        event["rights_record_ids"] = ["right-unknown"]

                indexed: list[str] = []
                linear: list[str] = []
                manifest_relations._validate_retrieval_event_relations(records, indexed)
                with _linear_indexes():
                    manifest_relations._validate_retrieval_event_relations(records, linear)

                self.assertEqual(indexed, linear)
                self.assertEqual(bool(indexed), variant != "original")


class ManifestIndexTests(unittest.TestCase):
    """Индексы не должны менять ошибки, историю или правила разрешения операций."""

    def _decision(
        self, identifier: str, *, subject_type: str = "artifact", status: str = "allowed",
    ) -> dict[str, Any]:
        """Создать минимум полей для независимой проверки группировки."""

        return {"decision_id": identifier, "decision_key": "shared-key", "subject_type": subject_type,
                "subject_id": "same-id", "operation": "acquisition", "status": status}

    def test_indexes_preserve_duplicates_order_and_subject_type(self) -> None:
        """Разные статусы и одинаковые ID разных типов не должны сливаться."""

        decisions = {identifier: self._decision(identifier, status=status)
                     for identifier, status in (("first", "blocked"), ("second", "allowed"))}
        decisions["event"] = self._decision("event", subject_type="retrieval")
        decisions["old"] = self._decision("old")
        original = copy.deepcopy(decisions)
        excluded = {"old"}
        keys = active_decisions_by_key(decisions, excluded)
        subjects = active_decisions_by_subject(decisions, excluded)

        self.assertEqual(keys["shared-key"], _linear_keys(decisions, excluded).get("shared-key"))
        self.assertEqual(subjects[("artifact", "same-id", "acquisition")],
                         _linear_subjects(decisions, excluded).get(("artifact", "same-id", "acquisition")))
        self.assertEqual([row["status"] for row in subjects[("artifact", "same-id", "acquisition")]],
                         ["blocked", "allowed"])
        self.assertEqual(len(subjects[("retrieval", "same-id", "acquisition")]), 1)
        self.assertEqual(decisions, original)

    def test_revision_lookup_uses_mapping_ids_work_context_and_sorted_order(self) -> None:
        """События артефакта или источника не попадают в ревизию одноимённой работы."""

        events = {
            "z": {"request_context_type": "work", "request_context_id": "same"},
            "ignored-artifact": {"request_context_type": "artifact", "request_context_id": "same"},
            "a": {"request_context_type": "work", "request_context_id": "same"},
            "ignored-source": {"request_context_type": "source", "request_context_id": "same"},
            "other": {"request_context_type": "work", "request_context_id": "other"},
        }
        original = copy.deepcopy(events)
        indexed = retrievals_by_work(events)
        linear = _LinearRetrievals(events)

        for work_id in ("same", "other", "missing"):
            self.assertEqual(indexed.get(work_id, []), linear.get(work_id, []))

        self.assertEqual(indexed["same"], ["a", "z"])
        self.assertEqual(events, original)

    def _registration_scenario(self, *, indexed: bool) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
        """Сравнить запись, обновление работы и файла, ревизии и точный повтор."""

        fixture = fixtures.ManifestStoreTests()
        fixture.setUp()

        try:
            with nullcontext() if indexed else _linear_indexes():
                initial = fixture.plan()
                results = [asdict(fixture.store.commit(initial))]
                updated = fixture.plan()
                work = updated.works[0]
                work["keywords"] = ["индекс"]
                work["updated_at"] = "2026-08-28T12:00:00+03:00"
                updated.work_update_reasons[work["work_id"]] = "Добавлено ключевое слово."
                artifact = updated.artifacts[0]
                artifact["qa_status"] = "passed"
                artifact["updated_at"] = "2026-08-28T12:00:00+03:00"
                updated.artifact_update_reasons[artifact["artifact_record_id"]] = "Проверен текст."
                results.append(asdict(fixture.store.commit(
                    updated, expected_snapshot_hashes=fixture.store.snapshot_hashes(),
                )))
                results.append(asdict(fixture.store.commit(updated)))
                self.assertEqual(sum(results[-1]["inserted"].values()), 0)
                self.assertEqual(sum(results[-1]["updated"].values()), 0)
                saved = {kind: fixture.store.path_for(kind).read_bytes()
                         for kind in manifests.REGISTRY_FILES if fixture.store.path_for(kind).exists()}

                return results, saved

        finally:
            fixture.tearDown()

    def test_full_registration_and_revision_bytes_match_linear_search(self) -> None:
        """Весь результат и файлы истории совпадают при линейном и индексном поиске."""

        self.assertEqual(self._registration_scenario(indexed=True), self._registration_scenario(indexed=False))

    def test_new_calls_do_not_reuse_changed_source_records(self) -> None:
        """Новые вызовы учитывают удаление и добавление решений и событий."""

        decisions = {"old": self._decision("old")}
        first = active_decisions_by_key(decisions, set())
        decisions.clear()
        decisions["new"] = self._decision("new", status="blocked")
        second = active_decisions_by_key(decisions, set())
        self.assertEqual(first["shared-key"][0]["decision_id"], "old")
        self.assertEqual(second["shared-key"][0]["decision_id"], "new")
        self.assertEqual(active_decisions_by_subject(decisions, {"new"}), {})
        self.assertEqual(retrievals_by_work({}), {})

    def test_coverage_errors_match_linear_lookup_for_missing_and_conflicting_decisions(self) -> None:
        """Не терять ошибки покрытия, supersedes и неразрешённое получение файла."""

        fixture = fixtures.ManifestStoreTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.store.commit(fixture.plan())
        original = {kind: {row[manifests.PRIMARY_FIELDS[kind]]: row for row in fixture.store.records(kind)}
                    for kind in manifests.REGISTRY_FILES}

        for variant in ("original", "missing", "blocked", "superseded", "duplicate", "pathless"):
            for coverage in (False, True):
                with self.subTest(variant=variant, coverage=coverage):
                    records = copy.deepcopy(original)
                    decision = next(row for row in records["operation_decisions"].values()
                                    if row["subject_type"] == "artifact" and row["operation"] == "acquisition")

                    if variant == "missing":
                        del records["operation_decisions"][decision["decision_id"]]

                    elif variant == "blocked":
                        decision["status"] = "blocked"

                    elif variant in {"superseded", "duplicate"}:
                        successor = copy.deepcopy(decision)
                        successor.update({"decision_id": "test:successor", "status": "blocked",
                                          "decision_at": "2026-08-28T12:00:00+03:00",
                                          "created_at": "2026-08-28T12:00:00+03:00"})

                        if variant == "superseded":
                            successor["supersedes_decision_id"] = decision["decision_id"]

                        records["operation_decisions"][successor["decision_id"]] = successor

                    elif variant == "pathless":
                        for artifact in records["artifacts"].values():
                            artifact["path"] = None

                    indexed_errors: list[str] = []
                    linear_errors: list[str] = []
                    fixture.store._validate_operation_decision_relations(
                        records, indexed_errors, require_coverage=coverage,
                    )

                    with _linear_indexes():
                        fixture.store._validate_operation_decision_relations(
                            records, linear_errors, require_coverage=coverage,
                        )

                    self.assertEqual(indexed_errors, linear_errors)

                    if coverage and variant == "missing":
                        self.assertTrue(any("нет активного решения acquisition" in item for item in indexed_errors))


if __name__ == "__main__":
    unittest.main()
