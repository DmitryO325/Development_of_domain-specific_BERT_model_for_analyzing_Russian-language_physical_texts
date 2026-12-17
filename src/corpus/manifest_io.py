"""Формат JSONL, контрольные суммы и запись файлов реестра."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile

from collections.abc import Iterable
from pathlib import Path
from typing import Any


class DuplicateJsonKeyError(ValueError):
    """JSON-объект содержит один ключ более одного раза."""


def canonical_json(record: Any) -> str:
    """Сериализовать значение в компактный JSON с упорядоченными ключами."""

    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Собрать JSON-объект и отклонить повторяющиеся ключи."""

    result: dict[str, Any] = {}

    for key, value in pairs:
        if key in result:
            raise DuplicateJsonKeyError(f"повторный ключ {key!r}")

        result[key] = value

    return result


def records_bytes(records: Iterable[dict[str, Any]]) -> bytes:
    """Сериализовать записи в исходном порядке, по одной строке JSONL."""

    return "".join(f"{canonical_json(record)}\n" for record in records).encode()


def sorted_records_bytes(records: dict[str, dict[str, Any]]) -> bytes:
    """Сериализовать снимок или историю в устойчивом порядке идентификаторов."""

    return records_bytes(records[record_id] for record_id in sorted(records))


def sha256_bytes(data: bytes) -> str:
    """Вычислить шестнадцатеричный SHA-256 для переданных байтов."""

    return hashlib.sha256(data).hexdigest()


def record_sha256(record: dict[str, Any]) -> str:
    """Вычислить SHA-256 записи в каноническом формате JSON без перевода строки."""

    return sha256_bytes(canonical_json(record).encode("utf-8"))


def sha256_file(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Вычислить SHA-256 файла, читая его блоками."""

    if chunk_size <= 0:
        raise ValueError("chunk_size должен быть больше нуля")

    digest = hashlib.sha256()

    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)

    return digest.hexdigest()


def replace_file_bytes(
    path: Path,
    parts: tuple[bytes, ...],
    *,
    suffix: str = "",
) -> None:
    """Записать части во временный файл рядом с целевым и заменить его."""

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}{suffix}.",
        dir=path.parent,
    )

    try:
        with os.fdopen(file_descriptor, "wb") as stream:
            for part in parts:
                stream.write(part)

            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary_name, path)

    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
