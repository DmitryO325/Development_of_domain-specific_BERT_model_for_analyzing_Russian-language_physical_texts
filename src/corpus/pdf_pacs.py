"""Чтение подписанного списка PACS из текстового слоя одной страницы PDF."""

from __future__ import annotations

import re

PACS_LABEL = re.compile(r"^[ \t]*PACS[ \t]*:[ \t]*", re.IGNORECASE)
PACS_START = re.compile(r"[0-9]{2}\.")
# В ЖЭТФ встречаются Hkm, -Ns и +b2. Для широкой группы нужны цифры,
# но отбрасывать хвост суффикса или приписывать ему исправление нельзя.
PACS_TOKEN = re.compile(r"[0-9]{2}\.[0-9]{2}\.(?:[A-Za-z]{2,3}|[+−–-][A-Za-z][A-Za-z0-9]?|[A-Za-z][+−–-])")


def pdf_pacs_lines(lines: list[str], start: int) -> tuple[list[str], int]:
    """Вернуть исходные токены поля и индекс последней занятой им строки."""

    if not 0 <= start < len(lines):
        raise ValueError("Номер строки PACS выходит за пределы страницы")

    marker = PACS_LABEL.match(lines[start])

    if marker is None:
        return [], start

    tokens: list[str] = []
    end = start
    pending = False

    for index in range(start, len(lines)):
        # У старых PDF ЖЭТФ символ разрыва страницы бывает внутри основного
        # текста. Важен только разрыв между строками самого поля.
        if index > start and lines[index - 1].endswith("\f"):
            break

        value = lines[index][marker.end():] if index == start else lines[index]
        value = value.strip()

        if not value and not tokens and index <= start + 1:
            continue

        if not PACS_START.match(value):
            break

        # На границе строк перечисление может продолжаться без запятой.
        # Запятая в конце последней строки, напротив, означает обрыв списка.
        pending = value.endswith((",", ";"))
        parts = re.split("[,;]", value[:-1] if pending else value)

        for part in parts:
            token = part.strip().removesuffix(".")

            if not PACS_TOKEN.fullmatch(token):
                return [], index

            tokens.append(token)

        end = index

    if pending:
        return [], end

    return list(dict.fromkeys(tokens)), end


def extract_pdf_pacs(text: str) -> list[str]:
    """
    Прочитать единственный подписанный список PACS на странице.

    Сохранённые суффиксы могут быть нестандартными. Для сравнения тематических
    групп берётся первая цифра токена. Неоднозначный список возвращается пустым.
    """

    if not isinstance(text, str):
        raise TypeError("Текст страницы PDF должен быть строкой")

    lines = text.splitlines(keepends=True)
    markers = [index for index, line in enumerate(lines) if PACS_LABEL.match(line)]

    if len(markers) != 1:
        return []

    tokens, _ = pdf_pacs_lines(lines, markers[0])

    return tokens
