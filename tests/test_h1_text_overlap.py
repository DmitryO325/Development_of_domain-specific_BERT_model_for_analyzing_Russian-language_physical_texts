"""Проверки порогов близости H1, сверки входных файлов и состава очереди."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from scripts.check_h1_text_overlap import _overlap, _rows, _shingles, check_text_overlap
from src.corpus.manifest_io import records_bytes, sha256_bytes


class TextOverlapTests(unittest.TestCase):
    """Проверить расчёт на искусственных строках и сохранение локального пакета."""

    def setUp(self) -> None:
        """Подготовить кандидатов, текст из резерва и строку без сверенных байтов."""

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.inventory = self.root / "inventory"
        self.inventory.mkdir()
        (self.root / "data").mkdir()
        self.output = self.inventory / "text_overlap"
        first = "один два три четыре пять шесть семь восемь девять"
        second = "облако дерево рыба лодка солнце осень ветер звезда"
        rows: list[dict[str, Any]] = []

        for name, text, reasons in (
            ("a", first, []), ("b", first.upper(), []), ("c", second, []),
            ("d", first + " десять", ["reserved_work_or_duplicate"]), ("e", "", ["invalid_pdf_parent"]),
        ):
            data = text.encode("utf-8")
            (self.root / "data" / name).write_bytes(data)
            rows.append({"artifact_record_id": name, "work_id": f"work:{name}", "text_path": f"data/{name}",
                         "text_sha256": sha256_bytes(data), "reasons": reasons,
                         "normalized_text_sha256": sha256_bytes(text.casefold().encode()) if text else None})

        self.rows = rows
        self._write_inventory(rows)

    def _write_inventory(self, rows: list[dict[str, Any]]) -> None:
        """Сохранить согласованный паспорт, перечень текстов и очередь кандидатов."""

        candidates = [row for row in rows if not row["reasons"]]
        files = {"texts.jsonl": records_bytes(rows), "candidates.jsonl": records_bytes(candidates)}

        for name, payload in files.items():
            (self.inventory / name).write_bytes(payload)

        summary = {"format_version": "h1-text-review-v1", "text_rows": len(rows), "review_candidates": len(candidates),
                   "outputs": {name: sha256_bytes(data) for name, data in files.items()}}
        (self.inventory / "summary.json").write_text(json.dumps(summary), encoding="utf-8")

    def _version_pair(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Подготовить кандидата и прежнюю версию текста той же работы из общего PDF."""

        path = self.root / "data" / "source.pdf"
        content = b"%PDF-1.7\n"
        path.write_bytes(content)
        digest = sha256_bytes(content)
        source = {
            "work_id": "work:a", "parent_artifact_id": f"sha256:{digest}", "pdf_sha256": digest,
            "pdf_path": "data/source.pdf", "reserved_work_ids": [], "reserved_reasons": [],
        }
        candidate = {**self.rows[0], **source}
        reference = {**self.rows[1], **source, "reasons": ["forbidden_characters"]}
        return candidate, reference

    def test_exact_thresholds_and_normalization(self) -> None:
        """Проверить равенство на каждом пороге, нормализацию и короткие тексты."""

        self.assertEqual(_shingles("ЁЖ! ШЕЛ. дом-2 тут"), {"еж шел дом 2 тут"})
        self.assertEqual(_shingles("очень короткая строка"), set())
        base = {str(number) for number in range(10)}
        partial = {str(number) for number in range(7)} | {"а", "б", "в", "г", "д", "е", "ж"}
        self.assertEqual((_overlap(base, partial) or {})["containment"], 0.7)
        self.assertIsNone(_overlap(base, partial - {"0"} | {"новое"}))
        # Шесть общих пятёрок из двенадцати разных дают ровно 0,5.
        first = {str(number) for number in range(9)}
        second = {str(number) for number in range(3, 12)}
        self.assertEqual((_overlap(first, second) or {})["jaccard"], 0.5)
        self.assertIsNone(_overlap(set(), first))

    def test_candidates_and_reserved_texts(self) -> None:
        """Сравнить каждый доступный текст, исключить обе стороны и сохранить одну строку."""

        report = check_text_overlap(self.root, self.inventory, self.output)
        self.assertEqual(report["compared_unique_pairs"], 6)
        self.assertEqual(report["matching_pairs"], 3)
        self.assertEqual(report["review_candidates"], 1)
        self.assertEqual(report["uncovered_records"], {"e": "no_verified_nonempty_text"})
        self.assertEqual(list(_rows(self.output / "review_candidates.jsonl",
                                    report["outputs"]["review_candidates.jsonl"])), ["c"])

        with self.assertRaises(FileExistsError):
            check_text_overlap(self.root, self.inventory, self.output)

    def test_versions_of_verified_pdf(self) -> None:
        """Записать совпадение обеих версий и оставить в очереди только пригодный текст."""

        candidate, reference = self._version_pair()
        self._write_inventory([candidate, reference])
        report = check_text_overlap(self.root, self.inventory, self.output)
        self.assertEqual(report["matching_pairs"], 1)
        self.assertEqual(report["same_pdf_version_pairs"], 1)
        self.assertEqual(report["blocking_pairs"], 0)
        self.assertEqual(report["review_candidates"], 1)

        pair = json.loads((self.output / "pairs.jsonl").read_bytes())
        self.assertEqual(pair["relation"], "same_pdf_version")
        self.assertEqual(pair["shared_pdf_sha256"], candidate["pdf_sha256"])
        self.assertEqual(pair["right_artifact_record_id"], reference["artifact_record_id"])
        self.assertEqual(json.loads((self.output / "review_candidates.jsonl").read_bytes()), candidate)

    def test_another_work_still_holds_candidate(self) -> None:
        """Оставить отвод по резервной работе даже при совпадении со своей прежней версией."""

        candidate, reference = self._version_pair()
        self._write_inventory([candidate, reference, self.rows[3]])
        report = check_text_overlap(self.root, self.inventory, self.output)
        self.assertEqual(report["matching_pairs"], 2)
        self.assertEqual(report["same_pdf_version_pairs"], 1)
        self.assertEqual(report["blocking_pairs"], 1)
        self.assertEqual(report["held_candidate_records"], 1)
        self.assertEqual(report["review_candidates"], 0)

        pairs = [json.loads(line) for line in (self.output / "pairs.jsonl").read_bytes().splitlines()]
        self.assertEqual({pair["right_work_id"]: pair["relation"] for pair in pairs},
                         {"work:a": "same_pdf_version", "work:d": "overlap_requires_review"})

    def test_unproven_or_reserved_versions_hold_candidate(self) -> None:
        """Сохранить отвод при другом источнике, неполных метаданных или отметке резерва."""

        candidate, reference = self._version_pair()
        for field, value in (
            ("work_id", "work:another"),
            ("pdf_sha256", None),
            ("pdf_sha256", "0" * 64),
            ("parent_artifact_id", None),
            ("parent_artifact_id", "sha256:" + "0" * 64),
            ("pdf_path", "data/another.pdf"),
            ("reserved_work_ids", ["work:a"]),
            ("reserved_reasons", ["mlm_pilot"]),
            ("reasons", ["reserved_work_or_duplicate"]),
            ("reasons", ["invalid_pdf_parent"]),
        ):
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as directory:
                self._write_inventory([candidate, {**reference, field: value}])
                output = Path(directory) / "overlap"
                report = check_text_overlap(self.root, self.inventory, output)
                self.assertEqual(report["same_pdf_version_pairs"], 0)
                self.assertEqual(report["review_candidates"], 0)
                pair = json.loads((output / "pairs.jsonl").read_bytes())
                self.assertEqual(pair["relation"], "overlap_requires_review")

    def test_changed_pdf_cannot_confirm_versions(self) -> None:
        """Проверить байты общего PDF перед сохранением кандидата."""

        self._write_inventory(list(self._version_pair()))
        (self.root / "data/source.pdf").write_bytes(b"other")
        report = check_text_overlap(self.root, self.inventory, self.output)
        self.assertEqual(report["blocking_pairs"], 1)
        self.assertEqual(report["review_candidates"], 0)

    def test_changed_text(self) -> None:
        """Остановиться на изменении байтов до появления результатов."""

        (self.root / "data" / "d").write_text("новая версия", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Изменились байты TXT"):
            check_text_overlap(self.root, self.inventory, self.output)
        self.assertFalse(self.output.exists())

    def test_changed_inventory_and_duplicates(self) -> None:
        """Отклонить неверный хеш JSONL, повторяющиеся записи и пустую строку."""

        path = self.inventory / "texts.jsonl"
        first = path.read_bytes().splitlines(keepends=True)[0]
        path.write_bytes(first * 2)

        with self.assertRaisesRegex(ValueError, "паспорту"):
            check_text_overlap(self.root, self.inventory, self.output)
        with self.assertRaisesRegex(ValueError, "повторный"):
            _rows(path, sha256_bytes(path.read_bytes()))

        path.write_bytes(first + b"\n")
        with self.assertRaisesRegex(ValueError, "пустая"):
            _rows(path, sha256_bytes(path.read_bytes()))


if __name__ == "__main__":
    unittest.main()
