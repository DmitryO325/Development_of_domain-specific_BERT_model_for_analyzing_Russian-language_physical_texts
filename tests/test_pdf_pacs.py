"""Проверка подписанного поля PACS на одной странице PDF."""

from __future__ import annotations

import unittest

from src.corpus.classification_codes import extract_classification_codes
from src.corpus.pdf_pacs import extract_pdf_pacs, pdf_pacs_lines


class PdfPacsTests(unittest.TestCase):
    """Проверить полное чтение группы, включая нестандартные суффиксы ЖЭТФ."""

    def test_continuation_after_nonstandard_suffix(self) -> None:
        """Перенос без запятой после Hkm не должен терять группу 40–49."""

        text = "Аннотация\nPACS:\n03.67.Hkm\n42.25.Ja,\n42.50.Dv\nВведение"
        tokens = extract_pdf_pacs(text)

        self.assertEqual(tokens, ["03.67.Hkm", "42.25.Ja", "42.50.Dv"])
        self.assertEqual({token[0] for token in tokens}, {"0", "4"})

    def test_unusual_endings_remain_literal(self) -> None:
        """Длинный суффикс или цифра после него остаются в исходном токене."""

        self.assertEqual(
            extract_pdf_pacs("PACS:\n03.65.Wj,\n02.70.-Ns,\n03.65.Xp\n1.\nВведение"),
            ["03.65.Wj", "02.70.-Ns", "03.65.Xp"],
        )
        self.assertEqual(
            extract_pdf_pacs("PACS: 73.40.Hm, 85.30.Vw, 76.40.+b2"),
            ["73.40.Hm", "85.30.Vw", "76.40.+b2"],
        )

    def test_inline_codes_keep_order_and_signs(self) -> None:
        """Сохраняются исходные знаки и порядок первого появления."""

        self.assertEqual(
            extract_pdf_pacs("  pacs: 67.10.−j; 61.05.cp, 67.10.−j, 64.70.Q-.\nDOI: 10.1/2"),
            ["67.10.−j", "61.05.cp", "64.70.Q-"],
        )

    def test_control_character_in_prose(self) -> None:
        """Разрывы вне поля не должны отменять разбор PACS старых PDF."""

        text = "Заголовок\fАннотация\nPACS:\n95.35.+d,\n98.35.-a\n1.\nВведение\fПродолжение"

        self.assertEqual(extract_pdf_pacs(text), ["95.35.+d", "98.35.-a"])

    def test_ambiguous_and_incomplete_lists(self) -> None:
        """Обрезанные поля и несколько подписей не дают уверенного списка."""

        for text in (
            "", "Указатель PACS: 42.25.Ja", "PACS:\n\n\n42.25.Ja",
            "PACS: 42.25.Ja,\nВведение", "PACS: 42.25.Ja; 42.50.",
            "PACS: 42.25.Ja\n42.50.Dv123", "PACS: 42.25.Ja и другие",
            "PACS: 42.25.Ja\nPACS: 42.50.Dv", "PACS:\f42.25.Ja",
        ):
            with self.subTest(text=text):
                self.assertEqual(extract_pdf_pacs(text), [])

    def test_candidates_keep_exact_evidence(self) -> None:
        """Для проверки кандидата нужны исходные переносы и отметка о суффиксе."""

        field = "PACS:\r\n03.67.Hkm\r\n42.25.Ja,\r\n42.50.Dv\r\n"
        record, = extract_classification_codes("Аннотация\r\n" + field + "Введение", pdf_page=True)

        self.assertEqual((record["line_start"], record["line_end"]), (2, 5))
        self.assertEqual(record["raw_excerpt"], field)
        self.assertEqual(record["raw_value"], "03.67.Hkm\r\n42.25.Ja,\r\n42.50.Dv")
        self.assertIn("invalid_code", record["flags"])
        self.assertEqual(record["codes"], ["42.25.Ja", "42.50.Dv"])

    def test_broken_continuation_needs_review(self) -> None:
        """Повреждённое продолжение не позволяет молча принять первую строку."""

        record, = extract_classification_codes("PACS: 03.65.Wj\n42.50.???\nВведение", pdf_page=True)

        self.assertEqual(record["line_end"], 2)
        self.assertIn("invalid_code", record["flags"])

    def test_ordinary_text_behavior_is_unchanged(self) -> None:
        """Общая обработка TXT не захватывает соседние строки без подписи."""

        record, = extract_classification_codes("PACS: 03.65.Wj\n42.50.Dv")

        self.assertEqual(record["codes"], ["03.65.Wj"])
        self.assertEqual(record["line_end"], 1)

    def test_invalid_start(self) -> None:
        """Ошибочный индекс не должен приводить к чтению конца страницы."""

        with self.assertRaises(ValueError):
            pdf_pacs_lines(["PACS: 42.50.Dv"], -1)
