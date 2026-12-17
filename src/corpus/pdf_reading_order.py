"""Проверка порядка чтения на локальной подборке из 16 страниц PDF."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from itertools import combinations
from pathlib import Path
from typing import NotRequired, TypedDict

REFERENCE_SHA256 = "3d61e7f671b3542cc8ac9d6e6da29ae5ffe0e3d1b6ecaeb589c64dcd2c77a29d"

# На этих страницах PyMuPDF переносил подписи к рисункам и таблицу за колонки.
_KNOWN_INVERSIONS = {
    11: {(first, second) for first in range(1, 4) for second in range(4, 8)},
    16: {(first, second) for first in range(1, 3) for second in range(3, 8)},
}


class Anchor(TypedDict):
    """Фраза визуального эталона или отдельно стоящий номер формулы."""

    phrase: str
    region: NotRequired[str]
    match: NotRequired[str]


class AnchorMatch(Anchor):
    """Ориентир и начала его вхождений в нормализованном тексте."""

    positions: list[int]


class ReferencePage(TypedDict):
    """Сведения о PDF и ориентиры в порядке чтения страницы."""

    id: int
    filename: str
    sha256: str
    anchors: list[Anchor]
    optional_anchors: NotRequired[list[Anchor]]
    note: NotRequired[str]


class PageResult(TypedDict):
    """Результат сверки всех ориентиров на одной странице."""

    id: int
    filename: str
    sha256: str
    status: str
    unique_count: int
    anchors: list[AnchorMatch]
    optional_anchors: list[AnchorMatch]
    observed_order: list[int]
    inversions: list[list[int]]


def load_verified_pages(reference_path: Path, pdf_dir: Path) -> list[ReferencePage]:
    """Сверить контрольные суммы визуального эталона и всех входных PDF."""

    reference_bytes = reference_path.read_bytes()

    if hashlib.sha256(reference_bytes).hexdigest() != REFERENCE_SHA256:
        raise ValueError("Изменился визуальный эталон. Для новой разметки нужна отдельная версия.")

    pages: list[ReferencePage] = json.loads(reference_bytes)["pages"]

    if [page["id"] for page in pages] != list(range(1, 17)):
        raise ValueError("В эталоне должны быть страницы с номерами от 1 до 16.")

    for page in pages:
        path = pdf_dir / page["filename"]

        if hashlib.sha256(path.read_bytes()).hexdigest() != page["sha256"]:
            raise ValueError(f"Исходный PDF отличается от размеченного: {path.name}")

    return pages


def normalize_for_search(text: str) -> str:
    """Привести текст к виду для сопоставления, сохранив границы строк."""

    text = unicodedata.normalize("NFKC", text).casefold().replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?<=[a-z])[-\u2010\u00ad][ \t]*\n[ \t]*(?=[a-z])", "", text)

    return text.replace("\u00ad", "")


def locate(text: str, anchor: Anchor) -> list[int]:
    """Найти начала всех вхождений ориентира в нормализованном тексте."""

    phrase = normalize_for_search(anchor["phrase"])

    if anchor.get("match") == "equation_label_line":
        if not phrase.isascii() or not phrase.isdecimal():
            raise ValueError("У формулы ожидается цифровой номер.")

        # В старых PDF вместо скобок в текстовом слое встречаются управляющие знаки.
        wrapper = r"[\t ()\[\]\x00-\x08\x0b-\x0c\x0e-\x1f]*"
        pattern = rf"^{wrapper}({re.escape(phrase)}){wrapper}$"

        return [match.start(1) for match in re.finditer(pattern, text, re.MULTILINE)]

    words = re.findall(r"[^\W_]+", phrase)

    if not words:
        raise ValueError("Контрольная фраза должна содержать слова.")

    pattern = r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, words)) + r"(?![^\W_])"

    return [match.start() for match in re.finditer(pattern, text)]


def check_page(page: ReferencePage, text: str) -> PageResult:
    """Найти уникальные ориентиры и пары с нарушенным порядком чтения."""

    normalized = normalize_for_search(text)
    anchors: list[AnchorMatch] = [
        {**anchor, "positions": locate(normalized, anchor)} for anchor in page["anchors"]
    ]
    optional: list[AnchorMatch] = [
        {**anchor, "positions": locate(normalized, anchor)}
        for anchor in page.get("optional_anchors", [])
    ]

    unique = [
        (number, anchor["positions"][0])
        for number, anchor in enumerate(anchors, 1)
        if len(anchor["positions"]) == 1
    ]
    inversions = [
        [first, second]
        for (first, left), (second, right) in combinations(unique, 2)
        if left > right
    ]

    if inversions:
        status = "нарушен"
    elif len(unique) == len(anchors):
        status = "сохранён"
    else:
        status = "не определён"

    return {
        "id": page["id"],
        "filename": page["filename"],
        "sha256": page["sha256"],
        "status": status,
        "unique_count": len(unique),
        "anchors": anchors,
        "optional_anchors": optional,
        "observed_order": [number for number, _ in sorted(unique, key=lambda item: item[1])],
        "inversions": inversions,
    }


def follow_up(page: ReferencePage, text: str) -> PageResult:
    """Повторить сверку с уточнениями транскрипции и номеров формул."""

    clarified: list[Anchor] = []

    for entry in page["anchors"]:
        anchor = entry.copy()

        if page["id"] == 5 and anchor["phrase"] == "the electron crosses the rear":
            anchor["phrase"] = "the ith electron crosses the rear"
        elif page["id"] == 9 and anchor["phrase"] == "Transverse probing":
            anchor["phrase"] = "3.1. Transverse probing"

        clarified.append(anchor)

    if page["id"] in {6, 7}:
        # Заменяем только самостоятельные строки с визуально сверенными номерами.
        labels = [
            re.escape(anchor["phrase"])
            for anchor in clarified
            if anchor.get("match") == "equation_label_line"
        ]

        if labels:
            label_line = r"(?m)^[ \t]*~(" + "|".join(labels) + r")![ \t]*$"
            text = re.sub(label_line, r"(\1)", text)

    return check_page({**page, "anchors": clarified}, text)


def regression_errors(row: PageResult) -> list[str]:
    """Перечислить потери ориентиров и перестановки сверх известных на этой странице."""

    page_id = row["id"]
    errors = []

    for number, anchor in enumerate(row["anchors"], 1):
        count = len(anchor["positions"])

        if count != 1:
            errors.append(
                f"Страница {page_id}, ориентир {number}: ожидалось одно вхождение, найдено {count}."
            )

    for number, anchor in enumerate(row["optional_anchors"], 1):
        if not anchor["positions"]:
            errors.append(f"Страница {page_id}: отсутствует дополнительный ориентир {number}.")

    known = _KNOWN_INVERSIONS.get(page_id, set())

    for first, second in row["inversions"]:
        if (first, second) not in known:
            errors.append(f"Страница {page_id}: нарушен порядок ориентиров {first} и {second}.")

    return errors
