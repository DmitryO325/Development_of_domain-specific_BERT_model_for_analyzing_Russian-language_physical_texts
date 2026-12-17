"""Проверки офлайн-отбора текстов H1 и переноса резерва через совпадения."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from scripts.prepare_h1_texts import prepare_h1_texts
from src.corpus.manifest_io import records_bytes, sha256_bytes

TEXT = "Физический опыт объясняет результаты измерения. " * 85


class H1TextReviewTests(unittest.TestCase):
    """Проверить отбор на небольших реестрах в отдельном каталоге."""

    def setUp(self) -> None:
        """Подготовить временный корпус, список резерва и пустые реестры."""

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "data").mkdir()
        (self.root / "manifests").mkdir()
        self.works: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.reserved = [{"work_id": "held", "reasons": ["validation"]}]

    def _add_article(self, work_id: str, text: str = TEXT) -> None:
        """Создать уникальный PDF, его TXT и карточку ожидающей проверки работы."""

        self.works.append({
            "work_id": work_id, "source_id": "journal", "source_group_id": "publisher",
            "title": f"Физический опыт {work_id}", "genre": "research_article",
            "language": "ru", "eligibility_status": "pending", "work_aliases": [],
        })
        parent_id = None

        for mode, data, extension in (("pdf", f"%PDF-1.6 {work_id}".encode(), "pdf"),
                                      ("plain_text", text.encode(), "txt")):
            path = Path("data") / f"{work_id}.{extension}"
            (self.root / path).write_bytes(data)
            digest = sha256_bytes(data)
            self.artifacts.append({
                "work_id": work_id, "artifact_record_id": f"{work_id}:{extension}", "artifact_id": f"sha256:{digest}",
                "sha256": digest, "bytes": len(data), "path": str(path), "parent_artifact_id": parent_id,
                "representation": mode, "qa_status": "not_evaluated", "content_role": "full_text",
                "acquisition_status": "retrieved", "extraction_status": "succeeded", "processing_status": "processed",
            })
            parent_id = f"sha256:{digest}"

    def _run(self, name: str = "output") -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Записать входные JSONL, выполнить команду и прочитать полный отчёт."""

        for filename, rows in (("manifests/works.jsonl", self.works), ("manifests/artifacts.jsonl", self.artifacts),
                               ("reserved.jsonl", self.reserved)):
            (self.root / filename).write_bytes(records_bytes(rows))

        summary = prepare_h1_texts(self.root, Path("reserved.jsonl"), Path(name))
        data = (self.root / name / "texts.jsonl").read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), summary["outputs"]["texts.jsonl"])
        return summary, [json.loads(line) for line in data.splitlines()]

    def test_select_text_and_preserve_registry_bytes(self) -> None:
        """Принять чистый русский текст, оставить QA и проверить воспроизводимость файлов."""

        self._add_article("article")
        summary, rows = self._run()
        self.assertEqual(summary["review_candidates"], 1)
        self.assertEqual(summary["candidates_by_source"], {"journal": 1})
        self.assertEqual(rows[0]["qa_status"], "not_evaluated")
        self.assertEqual(rows[0]["reasons"], [])
        self.assertEqual((self.root / "output/candidates.jsonl").read_bytes(), records_bytes(rows))
        self.assertNotIn(TEXT[:48].encode(), (self.root / "output/candidates.jsonl").read_bytes())
        self.assertEqual((self.root / "manifests/artifacts.jsonl").read_bytes(), records_bytes(self.artifacts))
        self.assertEqual((summary, rows), self._run("again"))

        with self.assertRaises(FileExistsError):
            self._run()

    def test_transitive_reserve_from_alias_through_versions_and_text(self) -> None:
        """Остановить все копии при цепочке из псевдонима, дубля и равного текста."""

        self._add_article("prior", TEXT + "процесс")
        self.works[-1]["work_aliases"] = ["held"]
        self._add_article("version", TEXT)
        self.works[-1]["duplicate_of_work_id"] = "prior"
        self._add_article("copy", TEXT.upper().replace(" ", "   "))
        summary, rows = self._run()
        self.assertEqual(summary["review_candidates"], 0)

        for row in rows:
            self.assertIn("reserved_work_or_duplicate", row["reasons"])
            self.assertEqual(row["reserved_reasons"], ["validation"])

    def test_reserve_via_parent_without_reading_its_quarantined_copy(self) -> None:
        """Резерв работает и при совпадении байтов PDF с карантинной карточкой."""

        self._add_article("held")
        self._add_article("second", TEXT + " новый")
        first_pdf, _, second_pdf, second_txt = self.artifacts
        second_pdf.update({key: first_pdf[key] for key in ("artifact_id", "bytes", "sha256", "path")})
        second_txt["parent_artifact_id"] = second_pdf["artifact_id"]
        self.works[0]["eligibility_status"] = "quarantined"
        (self.root / "data/held.txt").unlink()
        _, rows = self._run()
        self.assertIn("work_unavailable", rows[0]["reasons"])
        self.assertNotIn("file_integrity_error", rows[0]["reasons"])
        self.assertEqual(rows[1]["reserved_work_ids"], ["held"])

    def test_collapse_valid_copies_prefer_embedded_text(self) -> None:
        """При одинаковом русском тексте предпочитать проверенный встроенный слой OCR."""

        self._add_article("alpha")
        self.artifacts[-1]["representation"] = "ocr_text"
        self._add_article("beta", TEXT.upper())
        summary, rows = self._run()
        self.assertEqual(summary["review_candidates"], 1)
        self.assertEqual(rows[0]["preferred_artifact_record_id"], rows[1]["artifact_record_id"])
        self.assertEqual(rows[0]["reasons"], ["duplicate_representation"])

    def test_reject_damaged_bytes_and_mismatched_parent_work(self) -> None:
        """Исключить утраченный TXT, подмену PDF и ссылку на PDF другой работы."""

        for work_id in ("damaged", "missing", "foreign", "badpath"):
            self._add_article(work_id)
        path = self.root / str(self.artifacts[0]["path"])
        path.write_bytes(b"X" * path.stat().st_size)
        (self.root / "data/missing.txt").unlink()
        self.artifacts[5]["parent_artifact_id"] = self.artifacts[0]["artifact_id"]
        self.artifacts[7]["path"] = "../outside"
        summary, rows = self._run()
        self.assertEqual(summary["review_candidates"], 0)

        for row in rows:
            expected = "invalid_pdf_parent" if row["work_id"] == "foreign" else "file_integrity_error"
            self.assertIn(expected, row["reasons"])
            self.assertIsNone(row["normalized_text_sha256"])

    def test_tag_text_quality_and_hold_separate_genres(self) -> None:
        """Отметить ошибки кодировки, малую долю русского языка и отдельную группу препринтов."""

        self._add_article("symbols", TEXT + "\ufffd\ue000")
        self._add_article("encoding", TEXT + "(cid:39)")
        self._add_article("language", "a" * 10000 + "я" * 1400)
        self._add_article("short", "да")
        self._add_article("preprint", TEXT + "препринт")
        self.works[-1]["genre"] = "preprint"
        _, rows = self._run()
        reasons = {row["work_id"]: row["reasons"] for row in rows}
        self.assertEqual(reasons, {"symbols": ["forbidden_characters"], "encoding": ["encoding_damage_marker"],
                                   "language": ["insufficient_russian_text"], "short": ["insufficient_russian_text"],
                                   "preprint": ["review_genre_separately"]})

    def test_empty_reserve_fails_before_publication(self) -> None:
        """Не создавать видимость проверки оценки при пустом файле резерва."""

        self._add_article("article")
        self.reserved.clear()

        with self.assertRaisesRegex(ValueError, "пуст"):
            self._run()

        self.assertFalse((self.root / "output").exists())
