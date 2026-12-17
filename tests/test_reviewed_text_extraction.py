"""Проверки извлечения текста из отдельно рассмотренного инвентарного PDF."""

from __future__ import annotations

import io
import json
import tempfile
import unittest

from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts.rebuild_from_pdf import run_extraction
from src.corpus.derived_text_rights import load_derived_text_approval
from src.corpus.manifests import ManifestStore
from src.corpus.reviewed_pdf_storage import register_reviewed_pdf_storage
from tests.test_reviewed_pdf_storage import ReviewedPdfFixture


class ReviewedTextExtractionTests(unittest.TestCase):
    """Проверить извлечение и повторный запуск штатной команды на временном реестре."""

    def setUp(self) -> None:
        """Создать инвентарный PDF с одним проверенным событием и точечным согласием."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = ReviewedPdfFixture(Path(temporary.name))
        self.store = self.fixture.store
        self.arguments = [
            self.fixture.approval["candidate_file"],
            "--derived-storage-approval",
            str(self.fixture.approval_path),
            "--no-ocr",
            "--report",
            "report.jsonl",
        ]
        self.enterContext(
            patch(
                "src.corpus.reviewed_extraction_evidence.APPROVED_SCOPE_HASHES",
                {self.fixture.approval_digest},
            )
        )
        self.enterContext(patch("sys.stdout", new=io.StringIO()))

    def _run(self, extractor: MagicMock) -> int:
        """Выполнить команду в синтетическом проекте с его реестрами и PDF."""

        return run_extraction(
            self.arguments,
            project_root=self.fixture.root,
            schema_dir=self.store.schema_dir,
            extractor=extractor,
        )

    def test_requires_existing_current_parent_storage_before_extraction(self) -> None:
        """Само согласие на партию недостаточно до записи нового решения о хранении PDF."""

        extractor = MagicMock()
        before = self.store.snapshot_hashes()

        with self.assertRaisesRegex(ValueError, "хранения"):
            self._run(extractor)

        extractor.assert_not_called()
        self.assertEqual(self.store.snapshot_hashes(), before)

    def test_extraction_preserves_retrieval_and_reuses_verified_text(self) -> None:
        """Записать только новый TXT и хранение; при повторе сверить ранее полученные байты."""

        register_reviewed_pdf_storage(
            self.store, self.fixture.approval_path, apply=True
        )
        original_retrievals = self.store.records("retrieval_events")
        original_work = self.store.records("works")
        old_decisions = self.store.records("operation_decisions")
        extractor = MagicMock(
            return_value=("Синтетическое описание измерений.", "pdf", True)
        )

        self.assertEqual(self._run(extractor), 0)
        artifacts = self.store.records("artifacts")
        parent = next(
            row
            for row in artifacts
            if row["artifact_id"] == self.fixture.parent["artifact_id"]
        )
        child = next(
            row
            for row in artifacts
            if row["parent_artifact_id"] == parent["artifact_id"]
        )
        self.assertEqual(parent["acquisition_status"], "recorded")
        self.assertEqual(child["retrievals"], parent["retrievals"])
        self.assertEqual(child["extraction_status"], "succeeded")
        self.assertEqual(child["qa_status"], "not_evaluated")
        self.assertEqual(child["acquisition_status"], "retrieved")
        self.assertNotEqual(child["created_at"], original_retrievals[0]["retrieved_at"])
        self.assertEqual(self.store.records("works"), original_work)
        self.assertEqual(self.store.records("retrieval_events"), original_retrievals)
        new_decisions = [
            row
            for row in self.store.records("operation_decisions")
            if row not in old_decisions
        ]
        self.assertEqual(
            [
                (row["subject_id"], row["operation"], row["status"])
                for row in new_decisions
            ],
            [(child["artifact_record_id"], "storage", "allowed")],
        )
        before_repeat = self.store.snapshot_hashes()
        reused_extractor = MagicMock(
            side_effect=AssertionError("Нельзя повторно извлекать этот TXT")
        )
        self.assertEqual(self._run(reused_extractor), 0)
        reused_extractor.assert_not_called()
        report = json.loads((self.fixture.root / "report.jsonl").read_bytes())
        self.assertEqual(
            (report["status"], report["extracted_at"]), ("reused", child["created_at"])
        )
        self.assertEqual(before_repeat, self.store.snapshot_hashes())
        self.assertTrue(self.store.audit().ok)

    def test_scoped_lookup_reads_fixed_registry_snapshots(self) -> None:
        """Читать большие реестры один раз для каждой независимой проверки партии."""

        register_reviewed_pdf_storage(
            self.store, self.fixture.approval_path, apply=True
        )
        original_records = ManifestStore.records
        reads = []

        def count_records(store: ManifestStore, kind: str) -> list:
            """Посчитать полные чтения реестров при обработке PDF."""

            reads.append(kind)
            return original_records(store, kind)

        with patch.object(ManifestStore, "records", count_records):
            self.assertEqual(
                self._run(MagicMock(return_value=("", "pdf_unreadable", False))), 0
            )

        # Один снимок общего поиска по путям и один снимок для самого согласования.
        self.assertEqual(reads.count("artifacts"), 2)
        self.assertEqual(reads.count("operation_decisions"), 1)

    def test_registration_hold_applies_before_saved_result_is_reused(self) -> None:
        """Отложить исходник и явно отметить уже существующий TXT, сохранив его историю."""

        register_reviewed_pdf_storage(self.store, self.fixture.approval_path, apply=True)
        holds = self.fixture.approval_path.with_name("registration_holds.json")
        serialized = json.dumps({
            "approval_sha256": self.fixture.approval_digest,
            "by_pdf_sha256": {self.fixture.parent["sha256"]: "Страницы другой статьи"},
        })
        extractor = MagicMock(return_value=("Синтетическое описание измерений.", "pdf", True))
        holds.write_text(serialized)
        self.assertEqual(self._run(extractor), 1)
        extractor.assert_not_called()
        report_path = self.fixture.root / "report.jsonl"
        self.assertIn("Регистрация отложена", json.loads(report_path.read_bytes())["error_detail"])

        holds.unlink()
        self.assertEqual(self._run(extractor), 0)
        extractor.assert_called_once()
        before = self.store.snapshot_hashes()
        holds.write_text(serialized)
        report_path.unlink()
        with patch("scripts.rebuild_from_pdf._saved_extraction") as read_saved:
            self.assertEqual(self._run(extractor), 1)
            read_saved.assert_not_called()
        extractor.assert_called_once()
        report = json.loads(report_path.read_bytes())
        self.assertEqual(report["status"], "failed")
        self.assertIn("требуется проверка истории", report["error_detail"])
        self.assertEqual(self.store.snapshot_hashes(), before)

    def test_rejects_parent_after_storage_decision_is_removed(self) -> None:
        """Даже существующие права и свидетельства не заменяют текущую запись решения."""

        original = self.store.path_for("operation_decisions").read_bytes()
        register_reviewed_pdf_storage(
            self.store, self.fixture.approval_path, apply=True
        )
        scope = load_derived_text_approval(
            self.fixture.approval_path, project_root=self.fixture.root
        )
        parent = next(
            row
            for row in self.store.records("artifacts")
            if row["representation"] == "pdf"
        )
        scope.validate_parent(parent, store=self.store, at=parent["updated_at"])
        self.store.path_for("operation_decisions").write_bytes(original)

        with self.assertRaisesRegex(ValueError, "решение о хранении"):
            scope.validate_parent(parent, store=self.store, at=parent["updated_at"])

    def test_scoped_history_observes_replacements_in_other_subjects(self) -> None:
        """Учитывать замену основания или исполнения даже после изменения их области."""

        register_reviewed_pdf_storage(self.store, self.fixture.approval_path, apply=True)
        scope = load_derived_text_approval(self.fixture.approval_path, project_root=self.fixture.root)
        parent = next(row for row in self.store.records("artifacts") if row["representation"] == "pdf")
        right_id = next(identifier for identifier in parent["rights_record_ids"] if identifier.startswith("right:reviewed-pdf:"))
        scope.validate_parent(parent, store=self.store, at=parent["updated_at"])

        changes = (
            ("rights", "rights_record_id", "supersedes_rights_record_id", {"scope_id": "other-artifact"}),
            ("condition_fulfilments", "fulfilment_id", "supersedes_fulfilment_id", {"rights_record_id": "other-right"}),
        )
        for kind, identifier, previous, new_subject in changes:
            with self.subTest(kind=kind):
                path = self.store.path_for(kind)
                original = path.read_bytes()
                record = next(row for row in self.store.records(kind) if row["rights_record_id"] == right_id)
                replacement = {**record, **new_subject, identifier: "replacement", previous: record[identifier]}
                with path.open("a", encoding="utf-8") as file:
                    file.write(json.dumps(replacement) + "\n")

                with self.assertRaisesRegex(ValueError, "основание хранения|ограничение|не привязано"):
                    scope.validate_parent(parent, store=self.store, at=parent["updated_at"])
                path.write_bytes(original)
                scope.validate_parent(parent, store=self.store, at=parent["updated_at"])
