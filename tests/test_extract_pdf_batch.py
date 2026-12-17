"""Проверки кеша извлечения PDF и восстановления прерванной партии."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pymupdf

from scripts import extract_pdf_batch as batch
from src.corpus.manifests import sha256_bytes


class ExtractPdfBatchTests(unittest.TestCase):
    """Проверить извлечение и возобновление без обращения к рабочим реестрам."""

    def test_registration_hold_is_limited_to_approved_candidates(self) -> None:
        """Принимать запрет регистрации только для именованного PDF из данной партии."""

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            self.assertEqual(batch._registration_holds(package), {})
            digest = sha256_bytes(b"first")
            batch._write_jsonl_atomic(package / "candidates.jsonl", [{"pdf_sha256": digest}])
            approval = package / "approval.json"
            batch._save(approval, {"approved": True})
            selected = {"approval_sha256": sha256_bytes(approval.read_bytes()), "by_pdf_sha256": {digest: "Чужая статья"}}
            holds = package / "registration_holds.json"
            batch._save(holds, selected)
            self.assertEqual(batch._registration_holds(package), {digest: "Чужая статья"})

            for invalid in (
                None, {**selected, "approval_sha256": sha256_bytes(b"other")},
                {**selected, "by_pdf_sha256": {"чужой PDF": "Причина"}},
                {**selected, "by_pdf_sha256": {digest: "   "}},
            ):
                with self.subTest(invalid=invalid):
                    batch._save(holds, invalid)
                    with self.assertRaises(ValueError):
                        batch._registration_holds(package)

    def test_held_pdf_cannot_register_a_neighbors_text(self) -> None:
        """Пропустить чужой PDF и обработать проверенный источник того же текста."""

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            part = package / "run"
            part.mkdir()
            papers = [
                {"pdf_path": f"{name}.pdf", "pdf_sha256": sha256_bytes(name.encode())}
                for name in ("wrong", "correct")
            ]
            parameters = {"try_ocr": True}
            batch._write_jsonl_atomic(package / "candidates.jsonl", papers)
            batch._save(part / "settings.json", {"by_pdf_sha256": {row["pdf_sha256"]: parameters for row in papers}})
            approval = package / "approval.json"
            batch._save(approval, {"approved": True})
            reason = "На первой странице другая статья"
            batch._save(package / "registration_holds.json", {
                "approval_sha256": sha256_bytes(approval.read_bytes()), "by_pdf_sha256": {papers[0]["pdf_sha256"]: reason},
            })
            expected = ("Текст статьи", "pdf_ocr_layout", True)

            def register(_arguments: list[str], *, extractor: Any) -> int:
                """Проверить, что регистрацию чужого источника отклоняют до запуска OCR."""

                with self.assertRaisesRegex(ValueError, "Регистрация отложена") as caught:
                    extractor(package / "wrong.pdf", **parameters)
                self.assertEqual(str(caught.exception), f"Регистрация отложена: {reason}")
                self.assertEqual(extractor(package / "correct.pdf", **parameters), expected)
                return 1

            with (
                patch.object(batch, "PROJECT_ROOT", package), patch.object(batch, "_engine", return_value="test"),
                patch.object(batch, "_cached_text", return_value=expected) as extract,
                patch.object(batch, "run_extraction", side_effect=register),
            ):
                self.assertEqual(batch._run_part(package, part, workers=1), 1)
                extract.assert_called_once_with(
                    (package / "correct.pdf").resolve(), papers[1]["pdf_sha256"], parameters, package / "cache", "test",
                )

            failed = {
                "relative_path": "wrong.pdf", "status": "failed", "error_code": "ValueError",
                "error_detail": f"Регистрация отложена: {reason}",
            }
            self.assertTrue(batch._reviewed_hold(failed, {"wrong.pdf": reason}))
            self.assertFalse(batch._reviewed_hold(failed, {"correct.pdf": reason}))
            self.assertFalse(batch._reviewed_hold(failed, {"wrong.pdf": "Другая причина"}))
            self.assertFalse(batch._reviewed_hold({**failed, "error_detail": "Повреждён файл"}, {"wrong.pdf": reason}))

    def test_worker_extracts_readable_pdf_and_reuses_identical_result(self) -> None:
        """Прочитать реальный PDF в дочернем процессе и повторить запрос из кеша."""

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temporary:
            directory = Path(temporary).resolve()
            source = directory / "article.pdf"
            sentence = "Физические свойства кристалла измерили при низкой температуре."

            with pymupdf.open() as document:
                page = document.new_page()
                page.insert_htmlbox(page.rect, "<p>" + (sentence + " ") * 6 + "</p>")
                document.save(source)

            digest = sha256_bytes(source.read_bytes())
            settings = {"try_ocr": False, "ocr_layout": "single-column"}
            result = batch._cached_text(source, digest, settings, directory, "test-1")

            self.assertEqual(result[1:], ("pdf", True))
            self.assertEqual(" ".join(result[0].split()).count(sentence), 6)
            self.assertEqual(len(list(directory.glob("*.json"))), 1)
            saved_cache, = directory.glob("*.json")

            with patch.object(batch.subprocess, "run", wraps=subprocess.run) as worker:
                self.assertEqual(batch._cached_text(source, digest, settings, directory, "test-1"), result)
                worker.assert_not_called()
                self.assertEqual(batch._cached_text(source, digest, settings, directory, "test-2"), result)
                worker.assert_called_once()

            self.assertEqual(len(list(directory.glob("*.json"))), 2)

            saved_cache.write_bytes(b'{"checksum":')
            with patch.object(batch.subprocess, "run", wraps=subprocess.run) as worker:
                self.assertEqual(batch._cached_text(source, digest, settings, directory, "test-1"), result)
                self.assertEqual(batch._cached_text(source, digest, settings, directory, "test-1"), result)
                worker.assert_called_once()

            other_settings = {**settings, "ocr_layout": "ufn"}
            with patch.object(batch.subprocess, "run", wraps=subprocess.run) as worker:
                self.assertEqual(batch._cached_text(source, digest, other_settings, directory, "test-1"), result)
                worker.assert_called_once()

    def test_batch_retries_failed_part_and_retains_completed_part(self) -> None:
        """Повторить только сбойную порцию, сохранить оба TXT и общий счётчик."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "manifests" / "imports" / "sample"
            package.mkdir(parents=True)
            papers = []
            settings = {}

            for name in ("first", "second"):
                digest = sha256_bytes(name.encode())
                papers.append({"work_id": name, "pdf_sha256": digest, "pdf_path": f"{name}.pdf", "title": name})
                settings[digest] = {"try_ocr": False, "ocr_layout": "single-column"}

            candidates = package / "candidates.jsonl"
            batch._write_jsonl_atomic(candidates, papers)
            batch._save(package / "approval.json", {"candidate_sha256": sha256_bytes(candidates.read_bytes())})
            batch._save(package / "ocr_settings.json", {
                "format_version": "pdf-extraction-settings-v1", "by_pdf_sha256": settings,
            })
            attempted: list[str] = []

            def finish_part(command: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
                """Записать протокол дочернего процесса, имитируя единственный сбой."""

                self.assertFalse(check)
                directory = Path(command[command.index("--part") + 2])
                selected = json.loads((directory / "settings.json").read_bytes())["by_pdf_sha256"]
                paper, = (row for row in papers if row["pdf_sha256"] in selected)
                name = paper["work_id"]
                first_failure = name == "second" and name not in attempted
                attempted.append(name)
                text = root / f"{name}.txt"
                row = {
                    "work_id": None if first_failure else name, "relative_path": paper["pdf_path"],
                    "parent_artifact_id": None if first_failure else f"sha256:{paper['pdf_sha256']}",
                    "status": "failed" if first_failure else "registered",
                    "artifact_path": None, "artifact_id": None,
                }

                if not first_failure:
                    text.write_text(f"Текст {name}", encoding="utf-8")
                    row.update(artifact_path=text.name, artifact_id="sha256:" + sha256_bytes(text.read_bytes()))

                batch._write_jsonl_atomic(directory / "report.jsonl", [row])
                return subprocess.CompletedProcess(command, int(first_failure))

            with patch.object(batch, "PROJECT_ROOT", root), patch.object(batch.subprocess, "run", finish_part):
                self.assertEqual(batch._batch(package, workers=1, chunk_size=1), 1)
                status = json.loads((package / "run_status.json").read_bytes())
                self.assertEqual(status["statuses"], {"registered": 1, "failed": 1})

                with (
                    patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
                    self.assertRaisesRegex(RuntimeError, "прервана"),
                ):
                    batch._batch(package, workers=1, chunk_size=1)

                self.assertEqual(batch._batch(package, workers=1, chunk_size=1), 0)
                self.assertEqual(batch._batch(package, workers=1, chunk_size=1), 0)

            self.assertEqual(attempted, ["first", "second", "second"])
            status = json.loads((package / "run_status.json").read_bytes())
            self.assertEqual(status["expected"], 2)
            self.assertEqual(status["processed"], 2)
            self.assertEqual(status["statuses"], {"registered": 2})
            rows = batch._read_rows(root / status["report"])
            self.assertEqual([row["work_id"] for row in rows], ["first", "second"])

            batch._save(package / "registration_holds.json", {
                "approval_sha256": sha256_bytes((package / "approval.json").read_bytes()),
                "by_pdf_sha256": {papers[0]["pdf_sha256"]: "Текст другой статьи"},
            })
            with (
                patch.object(batch, "PROJECT_ROOT", root), patch.object(batch.subprocess, "run") as worker,
                self.assertRaisesRegex(ValueError, "уже зарегистрирован"),
            ):
                batch._batch(package, workers=1, chunk_size=1)
            worker.assert_not_called()

            (root / "second.txt").write_text("Другая редакция", encoding="utf-8")
            with patch.object(batch, "PROJECT_ROOT", root), self.assertRaisesRegex(ValueError, "сумма сохранённого TXT"):
                batch._verified_report(root / status["report"], papers)
