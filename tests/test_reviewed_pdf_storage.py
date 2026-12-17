"""Проверки текущего хранения PDF и неизменности исторических решений."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from src.corpus.journal_inventory_registration import reconcile_inventory_registration
from src.corpus.manifest_io import canonical_json, sha256_bytes
from src.corpus.manifests import ManifestPlan
from src.corpus.reviewed_pdf_storage import load_reviewed_pdf_approval, register_reviewed_pdf_storage
from tests.test_journal_inventory_registration import REGISTERED_AT
from tests.test_journal_registration import JournalFixture


class ReviewedPdfFixture:
    """Одна синтетическая статья из ЖЭТФ с сохранённой проверкой и согласием."""

    def __init__(self, root: Path) -> None:
        """Создать инвентарные записи HTML и PDF, исходные файлы и согласование."""

        root = root.resolve()
        collection = JournalFixture(root)
        self.store = collection.store()
        self.storage_right = collection.rights(status="prohibited")[1]
        self.article = collection.article()
        self.manifest_dir = self.store.manifest_dir
        plan, expected, _ = reconcile_inventory_registration(self.store, [self.article], registered_at=REGISTERED_AT)
        self.store.commit(plan, expected_snapshot_hashes=expected)
        self.parent = next(row for row in plan.artifacts if row["representation"] == "pdf")
        card = next(row for row in plan.artifacts if row["representation"] == "html")
        self.work = plan.works[0]
        self.at = "2026-10-15T10:00:00+00:00"
        self.root = root
        folder = self.manifest_dir / "imports" / "test_reviewed_pdf"
        folder.mkdir(parents=True)
        event_by_artifact = {row["request_context_id"]: row for row in plan.retrieval_events}
        event = event_by_artifact[self.parent["artifact_record_id"]]
        source = self.work["source_id"]
        self.candidate = {
            "work_id": self.work["work_id"], "source_id": source, "source_group_id": self.work["source_group_id"],
            "genre": self.work["genre"], "title": self.work["title"], "work_eligibility_status": "quarantined",
            "pdf_artifact_id": self.parent["artifact_id"], "pdf_artifact_record_id": self.parent["artifact_record_id"],
            "pdf_sha256": self.parent["sha256"], "pdf_path": self.parent["path"], "pdf_bytes": self.parent["bytes"],
            "retrieval_id": event["retrieval_id"],
        }
        check = {"work_id": self.work["work_id"], "pdf_sha256": self.parent["sha256"],
                 "source_group_id": self.work["source_group_id"], "article_html_sha256": card["sha256"],
                 "published_pdf_links_on_card": [{"html_attribute": "a.href", "reference": event["requested_url"]}],
                 "published_prior_issue_link_to_card": {"reference": self.article.document.url}}

        for artifact, key, role in ((self.parent, "pdf", "pdf"), (card, "article_card", "article")):
            event = event_by_artifact[artifact["artifact_record_id"]]
            check[key] = {
                "public_route": role, "http_status": 200, "requested_url": event["requested_url"],
                "final_url": event["final_url"], "retrieved_at": event["retrieved_at"], "retrieval_id": event["retrieval_id"],
                "artifact_record_id": artifact["artifact_record_id"], "body_sha256": event["response_sha256"],
                "response_metadata_sha256": event["response_metadata_sha256"], "verified_bytes": artifact["bytes"],
                "canonical_path": artifact["path"], "body_metadata_and_registry_agree": True, "robots_can_fetch": True,
                "observed_completion_gaps_meet_minimum": True, "redirect_observed": False,
            }

        self.approval = {
            "format_version": "journal-derived-text-scope-approval-v2", "decision_id": "DEC-025", "policy_id": "DEC-012",
            "approved": True, "approved_by": "user", "recorded_at": self.at,
            "basis_type": "lawful_access_research_assumption", "scope": "closed_noncommercial_local_extraction_and_derived_text_storage",
            "candidate_identity_fields": ["work_id", "pdf_artifact_record_id", "pdf_sha256"], "candidate_count": 1,
            "limits": dict.fromkeys(("new_downloads", "work_eligibility_promotion", "qa_promotion", "model_evaluation",
                                     "ml_training", "redistribution", "checkpoint_release"), False),
        }
        source_review = {"policy": "DEC-012", "reviewed_at": self.at, "sources": [{"source": source}]}
        for name, value, suffix in (("candidate", self.candidate, "jsonl"), ("http_review", check, "jsonl"),
                                    ("source_review", source_review, "json")):
            path = folder / f"{name}.{suffix}"
            data = (canonical_json(value) + "\n").encode()
            path.write_bytes(data)
            self.approval[f"{name}_file"] = path.relative_to(root).as_posix()
            self.approval[f"{name}_sha256"] = sha256_bytes(data)

        self.approval_path = folder / "approval.json"
        self.approval_path.write_text(canonical_json(self.approval), encoding="utf-8")
        self.approval_digest = sha256_bytes(self.approval_path.read_bytes())


class ReviewedPdfStorageTests(unittest.TestCase):
    """Проверить реальную запись временного реестра, отказ и повторный импорт."""

    def setUp(self) -> None:
        """Создать проверяемую партию и зарегистрировать SHA её тестового согласования."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fixture = ReviewedPdfFixture(Path(temporary.name))
        pin = patch("src.corpus.reviewed_extraction_evidence.APPROVED_SCOPE_HASHES", {self.fixture.approval_digest})
        pin.start()
        self.addCleanup(pin.stop)

    def test_apply_stores_files_and_only_supersedes_pdf_storage(self) -> None:
        """Записать весь пакет и убедиться, что разрешён только один новый предмет решения."""

        fixture = self.fixture
        store = fixture.store
        previous = {row["decision_id"]: row for row in store.records("operation_decisions")}
        historical_inputs = {key: store.path_for(key).read_bytes() for key in ("works", "retrieval_events")}
        preview = register_reviewed_pdf_storage(store, fixture.approval_path)
        self.assertTrue(preview.dry_run)
        evidence_dir = fixture.root / "data/raw/reviewed_pdf_registration/evidence"
        self.assertFalse(evidence_dir.exists())

        before = datetime.now(timezone.utc)
        result = register_reviewed_pdf_storage(store, fixture.approval_path, apply=True)
        after = datetime.now(timezone.utc)
        self.assertEqual(result.inserted["rights"], 1)
        self.assertEqual(result.updated["artifacts"], 1)
        self.assertEqual(result.inserted["operation_decisions"], 1)
        self.assertEqual(result.inserted["condition_fulfilments"], 1)
        self.assertEqual(result.written_blobs, 5)
        for key, data in historical_inputs.items():
            self.assertEqual(store.path_for(key).read_bytes(), data)

        right, = store.records("rights")
        self.assertLessEqual(before, datetime.fromisoformat(right["created_at"]))
        self.assertLessEqual(datetime.fromisoformat(right["created_at"]), after)
        entries = store.records("operation_decisions")
        decision, = [row for row in entries if row["decision_id"] not in previous]
        self.assertEqual((decision["status"], decision["operation"], decision["subject_type"]), ("allowed", "storage", "artifact"))
        self.assertEqual(decision["rights_record_ids"], [right["rights_record_id"]])
        self.assertEqual(decision["subject_id"], fixture.parent["artifact_record_id"])
        self.assertEqual(decision["decision_at"], right["created_at"])
        self.assertEqual(previous[decision["supersedes_decision_id"]]["status"], "unknown")
        self.assertEqual({row["decision_id"]: row for row in entries if row["decision_id"] in previous}, previous)
        parent, = [row for row in store.records("artifacts") if row["representation"] == "pdf"]
        for key in fixture.parent.keys() - {"updated_at", "rights_record_ids"}:
            self.assertEqual(parent[key], fixture.parent[key])

        approval = load_reviewed_pdf_approval(fixture.approval_path, project_root=fixture.root)
        for blob in approval.blobs:
            self.assertEqual((fixture.root / blob.relative_path).read_bytes(), blob.data)
        proof = evidence_dir / f"{right['rights_evidence_sha256']}.json"
        self.assertEqual(sha256_bytes(proof.read_bytes()), right["rights_evidence_sha256"])
        self.assertTrue(store.audit().ok, store.audit().errors)

        history = {key: store.path_for(key).read_bytes() for key in ("artifacts", "rights", "condition_fulfilments", "operation_decisions", "artifact_revisions")}
        repeat = register_reviewed_pdf_storage(store, fixture.approval_path, apply=True)
        self.assertFalse(any(repeat.inserted.values()) or any(repeat.updated.values()) or repeat.written_blobs)
        self.assertEqual({key: store.path_for(key).read_bytes() for key in history}, history)

    def test_corrupt_pdf_or_candidate_cannot_create_rights(self) -> None:
        """Остановить запись целой партии до изменения файлов при нарушении целостности."""

        fixture = self.fixture
        pdf = fixture.root / fixture.parent["path"]
        data = pdf.read_bytes()
        pdf.write_bytes(data[:-1])
        with self.assertRaisesRegex(ValueError, "байты PDF"):
            register_reviewed_pdf_storage(fixture.store, fixture.approval_path, apply=True)

        pdf.write_bytes(data)
        candidate_file = fixture.root / fixture.approval["candidate_file"]
        candidate_file.write_bytes(candidate_file.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            register_reviewed_pdf_storage(fixture.store, fixture.approval_path, apply=True)

        self.assertEqual(fixture.store.records("rights"), [])
        self.assertFalse((fixture.root / "data/raw/reviewed_pdf_registration/evidence").exists())

    def test_later_source_restriction_stops_entire_registration(self) -> None:
        """Проверить ограничение источника, внесённое после согласования партии."""

        fixture = self.fixture
        right = dict(fixture.storage_right, created_at="2026-10-16T00:00:00+00:00")
        fixture.store.commit(ManifestPlan(rights=[right]))

        with self.assertRaisesRegex(ValueError, "действующее ограничение"):
            register_reviewed_pdf_storage(fixture.store, fixture.approval_path, apply=True)

        self.assertEqual(fixture.store.records("rights"), [right])

    def test_later_retrieval_restriction_stops_registration(self) -> None:
        """Учитывать позднее ограничение на точный сохранённый ответ сервера."""

        fixture = self.fixture
        right = dict(fixture.storage_right, created_at="2026-10-16T00:00:00+00:00",
                     scope_type="retrieval", scope_id=fixture.candidate["retrieval_id"])
        fixture.store.commit(ManifestPlan(rights=[right]))

        with self.assertRaisesRegex(ValueError, "действующее ограничение"):
            register_reviewed_pdf_storage(fixture.store, fixture.approval_path, apply=True)

        self.assertEqual(fixture.store.records("rights"), [right])

    def test_rewritten_consent_cannot_extend_the_approved_batch(self) -> None:
        """Отклонить новый текст согласия даже при допустимом формате и источнике."""

        fixture = self.fixture
        changed = dict(fixture.approval, proposal="Другой пакет")
        fixture.approval_path.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256|утвержд"):
            register_reviewed_pdf_storage(fixture.store, fixture.approval_path, apply=True)

        self.assertEqual(fixture.store.records("rights"), [])

    def test_second_approval_preserves_the_first(self) -> None:
        """Прочитать оба согласования после добавления второй партии."""

        fixture = self.fixture
        second_path = fixture.approval_path.with_name("second_approval.json")
        second_approval = dict(fixture.approval, proposal="Повторная сверка")
        second_path.write_text(canonical_json(second_approval), encoding="utf-8")
        second_digest = sha256_bytes(second_path.read_bytes())
        approved = {fixture.approval_digest, second_digest}

        with patch("src.corpus.reviewed_extraction_evidence.APPROVED_SCOPE_HASHES", approved):
            for path, digest in ((fixture.approval_path, fixture.approval_digest), (second_path, second_digest)):
                with self.subTest(path=path):
                    package = load_reviewed_pdf_approval(path, project_root=fixture.root)
                    self.assertEqual(package.approval_sha256, digest)
