"""Исходные PACS проверенных журнальных карточек с происхождением из HTML."""

from __future__ import annotations

import re

from src.collect import jetp
from src.collect.journal_collection import decode_html

from .identity import canonicalize_url
from .journal_import import CollectedArticle
from .manifests import sha256_bytes

PACS_CODE_PATTERN = re.compile(
    r"[0-9]{2}\.[0-9]{2}\.(?:[A-Za-z]{2}|[+\-−][A-Za-z]|[A-Za-z][+\-−])"
)
PACS_FIELD_PATTERN = re.compile(r"PACS\s*:\s*(.*)", re.IGNORECASE)


class _UnsupportedPacsField(ValueError):
    """Неоднозначное опубликованное поле, которое нужно отложить для проверки."""


def _checked_codes(values: object) -> list[str]:
    """Проверить явно извлечённые значения, сохранив исходные буквы и знаки."""

    if not isinstance(values, list):
        raise _UnsupportedPacsField("Подписанное поле PACS должно содержать список кодов")

    codes: list[str] = []

    for value in values:
        if not isinstance(value, str) or PACS_CODE_PATTERN.fullmatch(value) is None:
            raise _UnsupportedPacsField("Подписанное поле PACS содержит неподдержанное значение")

        if value not in codes:
            codes.append(value)

    return codes


def _jetp_codes(article: CollectedArticle) -> list[str]:
    """Прочитать только подписанные поля первого уровня единственной карточки ЖЭТФ."""

    html = decode_html(article.card_response, jetp.DEFAULT_ENCODING)
    parser = jetp._parse_html(html)
    containers = [
        element for element in parser.elements
        if element.tag == "p" and
        (jetp._has_class(element, "article0") or jetp._has_class(element, "article1"))
    ]

    if len(containers) != 1:
        raise ValueError("Для PACS нужна единственная карточка статьи ЖЭТФ")

    codes: list[str] = []

    for element in containers[0].children:
        if (
            not isinstance(element, jetp._Element) or element.tag != "font"
            or not jetp._has_class(element, "pacs")
        ):
            continue

        # Тот же CSS-класс используется для DOI; вложенная литература
        # и неподписанные числовые фрагменты не являются полем PACS статьи.
        matched = PACS_FIELD_PATTERN.fullmatch(" ".join(element.text().split()))

        if matched is not None:
            codes.extend(value.strip() for value in re.split(r"[,;]", matched[1]))

    return _checked_codes(codes)


def article_pacs_signals(
    article: CollectedArticle,
) -> tuple[list[dict[str, str]], list[str]]:
    """Связать опубликованные PACS с точным HTML, не назначая метки классификации."""

    if not isinstance(article, CollectedArticle):
        raise ValueError("Для переноса PACS нужна проверенная журнальная карточка")

    if article.profile.source_id not in {"S01_UFN_RU", "S04_JETP_RU"}:
        return [], []

    try:
        if article.profile.source_id == "S01_UFN_RU":
            # read_collected_article уже сверил extra с повторным разбором
            # подписанного HTML-поля; неизменяемый JSON заново не расширяется.
            codes = _checked_codes(article.document.extra.get("pacs_codes_raw", []))

        else:
            codes = _jetp_codes(article)

    except _UnsupportedPacsField as exception:
        return [], [f"PACS отложены для проверки: {article.document.url}: {exception}"]

    if not codes:
        return [], []

    if canonicalize_url(article.card_response.requested_url) != canonicalize_url(article.document.url):
        raise ValueError("HTML-свидетельство PACS не соответствует адресу карточки статьи")

    response = article.card_response
    evidence_sha256 = sha256_bytes(response.body)

    signals = [{
        "code": code,
        "source_url": response.requested_url,
        "retrieved_at": response.retrieved_at,
        "evidence_sha256": evidence_sha256,
    } for code in codes]

    return signals, []
