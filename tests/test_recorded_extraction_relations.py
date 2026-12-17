"""Проверки происхождения TXT при новом решении о хранении инвентарного PDF."""

from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from scripts.rebuild_from_pdf import run_extraction
from src.corpus import manifest_artifacts, manifest_relations, reviewed_extraction_evidence
from src.corpus.derived_text_rights import attach_derived_storage
from src.corpus.extraction_registration import plan_extracted_text
from src.corpus.manifests import ManifestError, ManifestPlan, PRIMARY_FIELDS, REGISTRY_FILES
from src.corpus.reviewed_pdf_storage import register_reviewed_pdf_storage
from src.corpus.reviewed_text_extraction import load_reviewed_text_scope
from tests.test_reviewed_pdf_storage import ReviewedPdfFixture


class RecordedExtractionRelationTests(unittest.TestCase):
    """Проверить даже вручную изменённый план непосредственно в реестре."""

    def setUp(self) -> None:
        """Создать отдельный инвентарный PDF и применить проверку только к нему."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        fixture = ReviewedPdfFixture(Path(temporary.name))
        self.fixture = fixture
        pin = patch.object(reviewed_extraction_evidence, "APPROVED_SCOPE_HASHES", {fixture.approval_digest})
        pin.start()
        self.addCleanup(pin.stop)
        self.store = fixture.store
        register_reviewed_pdf_storage(self.store, fixture.approval_path, apply=True)
        self.parent = next(row for row in self.store.records("artifacts") if row["representation"] == "pdf")
        self.scope = load_reviewed_text_scope(fixture.approval_path, project_root=fixture.root)
        self.inputs = self.scope.commit_inputs(self.store, self.store.records("artifacts"))
        self.plan = self._prepare_text("Синтетическое описание материала.")
        self.child = self.plan.artifacts[0]
        self.events = {row["retrieval_id"]: row for row in self.store.records("retrieval_events")}
        self.rights = {row["rights_record_id"]: row for row in [*self.store.records("rights"), *self.plan.rights]}

    def _prepare_text(self, text: str) -> ManifestPlan:
        """Подготовить конкретные байты производного файла до изменения реестров."""

        at = datetime.now(timezone.utc).isoformat()
        plan = plan_extracted_text(
            self.parent, text, extraction_method="pdf", extraction_version="recorded-test-v1",
            extracted_at=at, rights_record_ids=(), scope=self.scope, store=self.store,
        )

        return attach_derived_storage(plan, scope=self.scope, parent=self.parent, store=self.store, at=at)

    def _lineage_error(
        self, *, events: dict[str, dict[str, Any]] | None = None,
        rights: dict[str, dict[str, Any]] | None = None,
    ) -> str | None:
        """Проверить родство при неизменных идентификаторах и переданных данных."""

        return manifest_artifacts.local_pdf_text_derivation_error(
            self.child, {self.parent["artifact_id"]: self.parent},
            self.events if events is None else events, self.rights if rights is None else rights,
        )

    def test_child_only_adds_storage_and_preserves_original_event(self) -> None:
        """Зафиксировать реальные операции и независимо перепроверить их по файлам."""

        history = self.store.path_for("retrieval_events").read_bytes()
        self.assertIsNone(self._lineage_error())
        self.store.commit(self.plan)
        self.assertEqual(self.store.path_for("retrieval_events").read_bytes(), history)
        operations = [
            (row["operation"], row["status"]) for row in self.store.records("operation_decisions")
            if row["subject_id"] == self.child["artifact_record_id"]
        ]
        self.assertEqual(operations, [("storage", "allowed")])
        self.assertTrue(self.store.audit().ok, self.store.audit().errors)

    def test_unrelated_append_after_ocr_preserves_both_results(self) -> None:
        """Принять результат штатной команды при изменении снимка прямо во время OCR."""

        work, = self.store.records("works")
        arrival = {
            **work, "work_id": "source:S04_JETP_RU:another", "work_aliases": [], "doi": None,
            "canonical_url": "https://example.invalid/another", "title": "Другая работа по физике",
        }
        def finish_extraction(*args: Any, **kwargs: Any) -> tuple[str, str, bool]:
            """Имитировать безопасное завершение соседней инвентаризации, пока извлекается текст."""

            self.store.commit(ManifestPlan(works=[arrival]))
            return "Синтетическое описание материала.", "pdf", True

        extractor = MagicMock(side_effect=finish_extraction)
        result = run_extraction(
            [self.fixture.approval["candidate_file"], "--derived-storage-approval", str(self.fixture.approval_path),
             "--no-ocr", "--report", "receipt.jsonl", "--extraction-version", "recorded-test-v1"],
            project_root=self.fixture.root, schema_dir=self.store.schema_dir, extractor=extractor,
        )
        self.assertEqual(result, 0)
        extractor.assert_called_once()
        self.assertIn(arrival, self.store.records("works"))
        self.assertIn(self.child["sha256"], {row["sha256"] for row in self.store.records("artifacts")})

    def test_concurrent_revocation_prevents_writing_prepared_text(self) -> None:
        """Учесть отзыв между извлечением и записью, когда прежнее решение PDF ещё есть."""

        condition, = self.store.records("condition_fulfilments")
        at = datetime.now(timezone.utc).isoformat()
        revoked = {
            **condition, "fulfilment_id": "revoked-before-text-commit", "status": "revoked",
            "created_at": at, "satisfied_at": at, "supersedes_fulfilment_id": condition["fulfilment_id"],
        }
        self.store.commit(ManifestPlan(condition_fulfilments=[revoked]))

        with self.assertRaisesRegex(ManifestError, "На момент записи"):
            self.inputs.commit(self.store, self.plan, dry_run=False)

        self.assertFalse((self.store.project_root / self.child["path"]).exists())

    def test_other_result_of_same_version_prevents_second_child(self) -> None:
        """Сохранить зарегистрированный конкурентом результат под теми же PDF и версией."""

        other = self._prepare_text("Другая синтетическая расшифровка.")
        self.inputs.commit(self.store, other, dry_run=False)

        with self.assertRaisesRegex(ManifestError, "производный файл|другой TXT"):
            self.inputs.commit(self.store, self.plan, dry_run=False)

        self.assertIn(other.artifacts[0], self.store.records("artifacts"))
        self.assertFalse((self.store.project_root / self.child["path"]).exists())

    def test_ordinary_or_broken_right_does_not_authorize_child(self) -> None:
        """Отклонить старое право, лишнее основание, подмену файла и другой список."""

        for right_id in self.rights:
            for fields in (
                {"basis_type": "explicit_license"}, {"rights_evidence_sha256": "f" * 64},
                {"scope_type": "work"}, {"status": "allowed"},
                {"rights_conditions": [reviewed_extraction_evidence.reviewed_storage_condition("e" * 64)]},
            ):
                with self.subTest(right=right_id, fields=fields):
                    rights = copy.deepcopy(self.rights)
                    rights[right_id].update(fields)
                    self.assertIsNotNone(self._lineage_error(rights=rights))

        self.child["rights_record_ids"].append(self.parent["rights_record_ids"][0])
        self.assertIsNotNone(self._lineage_error())

    def test_other_bytes_or_context_cannot_claim_recorded_event(self) -> None:
        """Отклонить чужой HTTP-ответ, повреждённые байты и изменённый результат запроса."""

        retrieval_id = self.child["retrievals"][0]["retrieval_id"]
        for fields in (
            {"outcome": "succeeded"}, {"http_status": 403}, {"response_sha256": "e" * 64},
            {"request_context_type": "work"}, {"request_context_id": self.child["artifact_record_id"]},
            {"response_path": self.child["path"]}, {"response_bytes": 1}, {"acquisition_scope": "sample"},
        ):
            with self.subTest(fields=fields):
                events = copy.deepcopy(self.events)
                events[retrieval_id].update(fields)
                self.assertIsNotNone(self._lineage_error(events=events))

    def test_historical_storage_approval_must_exist_at_extraction(self) -> None:
        """Отклонить TXT при удалённом доказательстве положительного решения о PDF."""

        self.store.commit(self.plan)
        records = {
            kind: {row[PRIMARY_FIELDS[kind]]: row for row in self.store.records(kind)} for kind in REGISTRY_FILES
        }
        decisions = records["operation_decisions"]
        storage = next(
            row for row in decisions.values() if row["subject_id"] == self.parent["artifact_record_id"]
            and row["operation"] == "storage" and row["status"] == "allowed"
        )
        del decisions[storage["decision_id"]]

        with self.assertRaisesRegex(ManifestError, "DEC-025"):
            manifest_relations.validate_relations(records, allow_unresolved_rights=True)

    def test_project_wide_fulfilment_cannot_replace_evidence_of_this_text(self) -> None:
        """Отклонить общее обещание или свидетельство другого файла при тех же правах."""

        for field, value in (("subject", "ruphysbert"), ("evidence_sha256", "d" * 64)):
            with self.subTest(field=field):
                plan = copy.deepcopy(self.plan)
                item = plan.condition_fulfilments[0]
                if field == "subject":
                    item.update(subject_type="project", subject_id=value)
                else:
                    item[field] = value

                with self.assertRaisesRegex(ManifestError, "свидетельством этого файла"):
                    self.store.preflight([plan])

    def test_audit_reads_individual_evidence_bytes(self) -> None:
        """Обнаружить замену содержимого свидетельства спустя время после регистрации."""

        self.store.commit(self.plan)
        digest = self.plan.rights[0]["rights_evidence_sha256"]
        path = self.store.project_root / reviewed_extraction_evidence.EVIDENCE_DIRECTORY / f"{digest}.json"
        path.write_bytes(b"{}")
        self.assertTrue(any("Повреждено свидетельство DEC-025" in item for item in self.store.audit().errors))
