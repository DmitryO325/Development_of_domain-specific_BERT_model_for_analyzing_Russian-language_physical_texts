#!/usr/bin/env python3
"""Подготовить очередь ручной проверки русскоязычных полных текстов для H1."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Команда запускается и как отдельный файл из scripts/.
sys.path.insert(0, str(PROJECT_ROOT))

from src.corpus.manifest_artifacts import resolve_data_path  # noqa: E402
from src.corpus.manifest_io import (  # noqa: E402
    object_without_duplicate_keys, records_bytes, sha256_bytes, sha256_file,
)
from src.corpus.manifest_types import ManifestError  # noqa: E402

TEXT_TYPES = {"plain_text", "ocr_text"}
ARTICLE_GENRES = {"research_article", "review_article", "short_communication", "other"}
MIN_CHARACTERS = 3000
MIN_RUSSIAN_LETTERS = 1000
MIN_RUSSIAN_FRACTION = 0.35
BAD_ENCODING = re.compile(r"\(cid:\d+\)|РџСЂР|РЅРёР")
EDITORIAL_TITLE = re.compile(r"некролог|памяти|содержание|указатель|список.*стате", re.IGNORECASE)


def _read_rows(path: Path) -> tuple[list[dict[str, Any]], str]:
    """Прочитать строки JSONL и посчитать хеш тех же байтов."""

    data = path.read_bytes()
    rows = []

    for line_number, line in enumerate(data.splitlines(), start=1):
        if line.strip():
            row = json.loads(line, object_pairs_hook=object_without_duplicate_keys)

            if not isinstance(row, dict):
                raise ValueError(f"{path}:{line_number}: ожидался JSON-объект")

            rows.append(row)

    return rows, sha256_bytes(data)


def _reserved_works(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Сохранить причины резерва для каждой упомянутой работы."""

    reserved: dict[str, set[str]] = defaultdict(set)

    for row in rows:
        work_id = row.get("work_id")
        reasons = row.get("reasons")

        if (not isinstance(work_id, str) or not work_id.strip()
                or not isinstance(reasons, list) or not reasons
                or any(not isinstance(reason, str) or not reason.strip() for reason in reasons)):
            raise ValueError("Для каждой резервной записи нужны work_id и непустой список reasons")

        reserved[work_id].update(reasons)

    if not reserved:
        raise ValueError("Список зарезервированных работ пуст")

    return reserved


def _check_file(root: Path, artifact: dict[str, Any], *, text: bool) -> str:
    """Сверить расположение, идентификатор, размер и SHA-256; TXT прочитать как UTF-8."""

    digest = artifact.get("sha256")
    relative_path = artifact.get("path")

    if (not isinstance(digest, str) or artifact.get("artifact_id") != f"sha256:{digest}"
            or not isinstance(relative_path, str) or not relative_path):
        raise ValueError("Не совпадают идентификатор, хеш или путь файла")

    path = resolve_data_path(root, relative_path)

    if not path.is_file() or path.stat().st_size != artifact.get("bytes"):
        raise ValueError("Файл отсутствует либо его размер не совпадает с реестром")

    data = path.read_bytes() if text else b""
    actual = sha256_bytes(data) if text else sha256_file(path)

    if actual != digest:
        raise ValueError("SHA-256 файла не совпадает с реестром")

    return data.decode("utf-8")


def _text_metrics(text: str, reasons: list[str]) -> dict[str, Any]:
    """Проверить пороги читаемости пилота 08 и вычислить отпечаток для поиска дублей."""

    letters = sum(character.isalpha() for character in text)
    russian = len(re.findall(r"[А-Яа-яЁё]", text))
    fraction = russian / max(1, letters)
    forbidden = sum(
        character == "\ufffd"
        or (character not in "\r\n\t" and unicodedata.category(character) in {"Cc", "Co", "Cs", "Cn"})
        for character in text
    )

    if len(text) < MIN_CHARACTERS or russian < MIN_RUSSIAN_LETTERS or fraction < MIN_RUSSIAN_FRACTION:
        reasons.append("insufficient_russian_text")

    if forbidden:
        reasons.append("forbidden_characters")

    if BAD_ENCODING.search(text):
        reasons.append("encoding_damage_marker")

    normalized = " ".join(unicodedata.normalize("NFC", text).casefold().split())

    return {
        "characters": len(text), "russian_letters": russian, "russian_fraction_of_letters": fraction,
        "forbidden_characters": forbidden,
        "normalized_text_sha256": sha256_bytes(normalized.encode("utf-8")) if normalized else None,
    }


def _review_text(
    root: Path, artifact: dict[str, Any], parent: dict[str, Any], work: dict[str, Any],
) -> dict[str, Any]:
    """Проверить, можно ли предъявить эту копию статьи для ручного просмотра."""

    reasons: list[str] = []
    row = {
        "work_id": artifact["work_id"], "title": work.get("title"), "source_id": work.get("source_id"),
        "source_group_id": work.get("source_group_id"), "genre": work.get("genre"),
        "eligibility_status": work.get("eligibility_status"), "qa_status": artifact.get("qa_status"),
        "representation": artifact["representation"], "artifact_record_id": artifact["artifact_record_id"],
        "text_path": artifact.get("path"), "text_sha256": artifact.get("sha256"),
        "parent_artifact_id": artifact.get("parent_artifact_id"), "pdf_path": parent.get("path"),
        "pdf_sha256": parent.get("sha256"), "normalized_text_sha256": None, "reasons": reasons,
    }

    if work.get("eligibility_status") not in {"pending", "eligible"}:
        reasons.append("work_unavailable")

    if (not parent or parent.get("representation") != "pdf" or parent.get("parent_artifact_id")
            or parent.get("work_id") != artifact["work_id"]):
        reasons.append("invalid_pdf_parent")

    if (any(record.get("acquisition_status") != "retrieved" for record in (parent, artifact))
            or any(record.get("qa_status") not in {"not_evaluated", "passed"} for record in (parent, artifact))
            or any(record.get("processing_status") == "rejected" for record in (parent, artifact))):
        reasons.append("artifact_unavailable")

    if (artifact.get("content_role") != "full_text" or parent.get("content_role") != "full_text"
            or artifact.get("extraction_status") != "succeeded"):
        reasons.append("not_extracted_full_text")

    if reasons:
        return row

    try:
        _check_file(root, parent, text=False)
        text = _check_file(root, artifact, text=True)

    except (OSError, ValueError, ManifestError) as exception:
        reasons.append("file_integrity_error")
        row["file_error"] = str(exception)
        return row

    row.update(_text_metrics(text, reasons))

    if work.get("duplicate_of_work_id"):
        reasons.append("declared_duplicate")

    if work.get("language") != "ru":
        reasons.append("work_language")

    if work.get("genre") not in ARTICLE_GENRES or EDITORIAL_TITLE.search(work.get("title", "")):
        reasons.append("review_genre_separately")

    return row


class _WorkGroups:
    """Связанные работы с общим идентификатором, файлом или нормализованным текстом."""

    def __init__(self) -> None:
        """Подготовить указатели на представителей групп."""

        self.parents: dict[str, str] = {}

    def representative(self, work_id: str) -> str:
        """Найти представителя и укоротить путь для следующего запроса."""

        while work_id in self.parents:
            parent = self.parents[work_id]
            self.parents[work_id] = self.parents.get(parent, parent)
            work_id = self.parents[work_id]

        return work_id

    def link(self, first: str, second: str) -> None:
        """Объединить две группы, сохранив воспроизводимый идентификатор."""

        left = self.representative(first)
        right = self.representative(second)

        if left != right:
            self.parents[max(left, right)] = min(left, right)


def _apply_reserve(
    works: dict[str, dict[str, Any]], artifacts: list[dict[str, Any]], rows: list[dict[str, Any]],
    reserved: dict[str, set[str]],
) -> None:
    """Распространить резерв через связанные записи и оставить одну пригодную копию."""

    groups = _WorkGroups()

    for work_id, work in works.items():
        for alias in work.get("work_aliases", []):
            groups.link(work_id, alias)

        if previous := work.get("duplicate_of_work_id"):
            groups.link(work_id, previous)

    owners: dict[str, str] = {}

    for artifact in artifacts:
        if artifact["representation"] not in TEXT_TYPES | {"pdf"}:
            continue

        work_id = artifact["work_id"]
        # Здесь достаточно метаданных даже для файлов, которые нельзя открывать.
        for key in (artifact.get("artifact_id"), artifact.get("parent_artifact_id")):
            if key:
                groups.link(work_id, owners.setdefault(key, work_id))

    for row in rows:
        if key := row["normalized_text_sha256"]:
            groups.link(row["work_id"], owners.setdefault(f"normalized:{key}", row["work_id"]))

    held_ids: dict[str, list[str]] = defaultdict(list)

    for work_id in sorted(reserved):
        held_ids[groups.representative(work_id)].append(work_id)

    selected: dict[str, str] = {}

    for row in sorted(rows, key=lambda item: (item["representation"] != "plain_text", item["artifact_record_id"])):
        group = groups.representative(row["work_id"])
        row["group_id"] = group
        row["reserved_work_ids"] = held_ids.get(group, [])
        row["reserved_reasons"] = sorted({reason for key in row["reserved_work_ids"] for reason in reserved[key]})

        if row["reserved_work_ids"]:
            row["reasons"].append("reserved_work_or_duplicate")

        if not row["reasons"]:
            if group in selected:
                row["reasons"].append("duplicate_representation")
                row["preferred_artifact_record_id"] = selected[group]
            else:
                selected[group] = row["artifact_record_id"]


def prepare_h1_texts(project_root: Path, reserved_path: Path, output_dir: Path) -> dict[str, Any]:
    """Собрать пакет проверки из локальных реестров, не меняя исходные записи."""

    root = project_root.resolve()
    output = root / output_dir

    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Каталог уже существует: {output}")

    paths = {"works": root / "manifests/works.jsonl", "artifacts": root / "manifests/artifacts.jsonl",
             "reserved": root / reserved_path}
    work_rows, work_hash = _read_rows(paths["works"])
    artifacts, artifact_hash = _read_rows(paths["artifacts"])
    hold_rows, hold_hash = _read_rows(paths["reserved"])
    source_hashes = {"works": work_hash, "artifacts": artifact_hash, "reserved": hold_hash}

    works = {row["work_id"]: row for row in work_rows}
    parents = {(row["work_id"], row["artifact_id"]): row for row in artifacts if row["representation"] == "pdf"}
    text_rows = [row for row in artifacts if row["representation"] in TEXT_TYPES]

    if len(works) != len(work_rows) or len({row["artifact_record_id"] for row in artifacts}) != len(artifacts):
        raise ValueError("В исходном реестре повторяется первичный ключ")

    if len(parents) != sum(row["representation"] == "pdf" for row in artifacts):
        raise ValueError("Повторяется PDF с одним artifact_id и work_id")

    reserved = _reserved_works(hold_rows)
    rows = [
        _review_text(root, artifact, parents.get((artifact["work_id"], artifact.get("parent_artifact_id")), {}),
                     works.get(artifact["work_id"], {}))
        for artifact in sorted(text_rows, key=lambda row: row["artifact_record_id"])
    ]
    _apply_reserve(works, artifacts, rows, reserved)
    candidates = [row for row in rows if not row["reasons"]]
    payloads = {"texts.jsonl": records_bytes(rows), "candidates.jsonl": records_bytes(candidates)}
    summary = {
        "format_version": "h1-text-review-v1",
        "purpose": "Очередь проверки для H1. Жанр, допуск к обучению и качество требуют отдельной проверки.",
        "inputs": {name: {"path": str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
                          "sha256": source_hashes[name]} for name, path in paths.items()},
        "outputs": {name: sha256_bytes(data) for name, data in payloads.items()},
        "script_sha256": sha256_file(Path(__file__)),
        "unicode_version": unicodedata.unidata_version,
        "minimum_characters": MIN_CHARACTERS, "minimum_russian_letters": MIN_RUSSIAN_LETTERS,
        "minimum_russian_fraction_of_letters": MIN_RUSSIAN_FRACTION,
        "text_rows": len(rows), "reserved_work_ids": len(reserved), "review_candidates": len(candidates),
        "all_by_source": dict(Counter(row["source_id"] or "unknown" for row in rows)),
        "candidates_by_source": dict(Counter(row["source_id"] for row in candidates)),
        "exclusion_reasons": dict(Counter(reason for row in rows for reason in row["reasons"])),
        "duplicate_check": "Проверены общие PDF, точные SHA текстов, NFC/casefold со свёрнутыми пробелами, "
                           "work_aliases и duplicate_of_work_id. Близость текстов здесь не оценивается.",
    }
    payloads["summary.json"] = (json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()

    if any(sha256_file(path) != source_hashes[name] for name, path in paths.items()):
        raise ValueError("Во время отбора изменился входной файл; повторите команду")

    output.mkdir(parents=True, exist_ok=False)
    created = []

    try:
        for name, data in payloads.items():
            path = output / name
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)

    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        output.rmdir()
        raise

    return summary


def main(arguments: list[str] | None = None) -> int:
    """Запустить проверку и вывести размер очереди ручного просмотра."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT, help="Корень локальной копии проекта")
    parser.add_argument("--reserved", type=Path, required=True, help="JSONL зарезервированных работ и причин")
    parser.add_argument("--output-dir", type=Path, required=True, help="Новый каталог результатов")
    options = parser.parse_args(arguments)

    try:
        summary = prepare_h1_texts(options.project_root, options.reserved, options.output_dir)

    except (KeyError, OSError, ValueError) as exception:
        parser.error(str(exception))

    print(f"Проверено текстовых записей: {summary['text_rows']}; для просмотра: {summary['review_candidates']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
