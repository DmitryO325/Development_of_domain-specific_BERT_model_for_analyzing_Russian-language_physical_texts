"""Проверки порядка чтения в текстовом слое PDF."""

from __future__ import annotations

import os
import tempfile
import unittest

from pathlib import Path

import pymupdf

from src.collect.pdf_text import extract_text_from_pdf
from src.corpus.pdf_reading_order import (
    ReferencePage,
    check_page,
    follow_up,
    load_verified_pages,
    regression_errors,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REFERENCE = PROJECT_ROOT / "data/qa/pdf_reading_order_20261207_v1/reference.json"


def _example_page(page_id: int = 1) -> ReferencePage:
    """Создать короткий эталон с независимыми ориентирами и подписью."""

    return {
        "id": page_id,
        "filename": "example.pdf",
        "sha256": "",
        "anchors": [{"phrase": word} for word in ("alpha", "beta", "gamma", "delta")],
        "optional_anchors": [{"phrase": "caption"}],
    }


class ReadingOrderTests(unittest.TestCase):
    """Проверить извлечение и обнаружение изменений на открытых примерах."""

    def test_extract_real_pdf(self) -> None:
        """Прочитать ориентиры через тот же извлекатель, что и при обработке статей."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "example.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                page.insert_text((72, 72), "alpha beta")
                page.insert_text((320, 72), "gamma delta")
                page.insert_text((72, 150), "caption")
                document.save(str(path))

            result = check_page(_example_page(), extract_text_from_pdf(path))

        self.assertEqual(regression_errors(result), [])

    def test_missing_ambiguous_or_reversed_anchor(self) -> None:
        """Потеря, повтор ориентира и новая перестановка должны быть заметны."""

        for text in (
            "alpha gamma delta caption",
            "alpha beta beta gamma delta caption",
            "beta alpha gamma delta caption",
            "alpha beta gamma delta",
        ):
            with self.subTest(text=text):
                self.assertTrue(regression_errors(check_page(_example_page(), text)))

    def test_only_known_inversions_are_allowed(self) -> None:
        """Прежняя перестановка и её исправление допустимы, новая даёт ошибку."""

        examples = (
            (11, "alpha beta delta gamma caption"),
            (16, "alpha gamma beta delta caption"),
        )
        for page_id, known_order in examples:
            page = _example_page(page_id)
            with self.subTest(page_id=page_id):
                self.assertEqual(regression_errors(check_page(page, known_order)), [])
                self.assertEqual(regression_errors(check_page(page, "alpha beta gamma delta caption")), [])
                self.assertTrue(regression_errors(check_page(page, "beta alpha gamma delta caption")))

    def test_equation_label_is_distinct_from_inline_reference(self) -> None:
        """Ссылку в абзаце и номер формулы на полях учитывают по-разному."""

        page = _example_page(7)
        page["anchors"] = [
            {"phrase": "alpha"},
            {"phrase": "40", "match": "equation_label_line"},
            {"phrase": "delta"},
        ]
        result = follow_up(page, "alpha in Eq. (40)\n~40!\ndelta caption")
        self.assertEqual(regression_errors(result), [])
        self.assertTrue(regression_errors(follow_up(page, "alpha in Eq. (40)\ndelta caption")))


class LocalReadingOrderTests(unittest.TestCase):
    """Проверить исходные страницы статей при наличии локального набора."""

    def test_reference_pages(self) -> None:
        """Сравнить каждый PDF с визуальной разметкой и известными перестановками."""

        configured_dir = os.environ.get("RUPHYSBERT_PDF_QA_DIR")
        pdf_dir = Path(configured_dir).expanduser() if configured_dir else Path.home() / "Downloads/тестировние"
        if configured_dir is None and not (pdf_dir.is_dir() and REFERENCE.is_file()):
            self.skipTest("Для проверки 16 страниц нужны исходные PDF и локальный reference.json")

        for page in load_verified_pages(REFERENCE, pdf_dir):
            with self.subTest(page=page["id"], filename=page["filename"]):
                row = follow_up(page, extract_text_from_pdf(pdf_dir / page["filename"]))
                self.assertEqual(regression_errors(row), [])
