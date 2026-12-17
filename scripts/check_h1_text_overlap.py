#!/usr/bin/env python3
"""Проверка близких текстов в очереди H1 по общим последовательностям из пяти слов."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# Поддерживаем прямой запуск файла из scripts/.
sys.path.insert(0, str(PROJECT_ROOT))

from src.corpus.manifest_artifacts import resolve_data_path  # noqa: E402
from src.corpus.manifest_io import (  # noqa: E402
    object_without_duplicate_keys, records_bytes, sha256_bytes, sha256_file,
)
from src.corpus.manifest_types import ManifestError  # noqa: E402

WORDS = re.compile(r"[a-zа-яё0-9]+")
SHINGLE_SIZE = 5
TEXT_VERSION_REASONS = frozenset({
    "forbidden_characters", "encoding_damage_marker", "insufficient_russian_text", "duplicate_representation",
})


def _shingles(text: str) -> set[str]:
    """Выделить уникальные пятёрки слов с нормализацией из пилота 08."""

    words = WORDS.findall(text.casefold().replace("ё", "е"))
    return {" ".join(words[index:index + SHINGLE_SIZE]) for index in range(len(words) - SHINGLE_SIZE + 1)}


def _overlap(first: set[str], second: set[str]) -> dict[str, int | float] | None:
    """Вернуть точные размеры и доли, если пара достигает хотя бы одного порога."""

    common = len(first.intersection(second))
    union = len(first) + len(second) - common
    smaller = min(len(first), len(second))

    # Пороговые сравнения в целых числах точно включают граничные значения 1/2 и 7/10.
    if not smaller or (2 * common < union and 10 * common < 7 * smaller):
        return None

    return {
        "common": common, "left_shingles": len(first), "right_shingles": len(second),
        "jaccard": common / union, "containment": common / smaller,
    }


def _rows(path: Path, expected_digest: str) -> dict[str, dict[str, Any]]:
    """Проверить хеш JSONL, уникальность ключей JSON и идентификаторов артефактов."""

    data = path.read_bytes()

    if sha256_bytes(data) != expected_digest:
        raise ValueError(f"{path.name}: файл не соответствует паспорту инвентаризации")

    rows: dict[str, dict[str, Any]] = {}

    for number, line in enumerate(data.splitlines(), start=1):
        try:
            row = json.loads(line, object_pairs_hook=object_without_duplicate_keys)
        except ValueError as exception:
            raise ValueError(f"{path.name}:{number}: пустая или некорректная строка JSON") from exception

        if not isinstance(row, dict):
            raise ValueError(f"{path.name}:{number}: ожидался JSON-объект")

        identifier = row.get("artifact_record_id")
        work_id = row.get("work_id")
        reasons = row.get("reasons")

        if (not isinstance(identifier, str) or not identifier.strip() or identifier in rows
                or not isinstance(work_id, str) or not work_id.strip() or not isinstance(reasons, list)
                or any(not isinstance(reason, str) or not reason.strip() for reason in reasons)):
            raise ValueError(f"{path.name}:{number}: некорректные поля или повторный artifact_record_id")

        rows[identifier] = row

    return rows


def _signature(root: Path, row: dict[str, Any]) -> set[str]:
    """Сверить TXT с инвентаризацией, включая отпечаток нормализованного текста."""

    path = resolve_data_path(root, row["text_path"])
    content = path.read_bytes()

    if sha256_bytes(content) != row["text_sha256"]:
        raise ValueError(f"Изменились байты TXT: {path}")

    text = content.decode("utf-8")
    normalized = " ".join(unicodedata.normalize("NFC", text).casefold().split())

    if not normalized or sha256_bytes(normalized.encode("utf-8")) != row["normalized_text_sha256"]:
        raise ValueError(f"Не совпал отпечаток нормализованного TXT: {path}")

    return _shingles(text)


def _verified_version_pdf(
    root: Path, candidate: dict[str, Any], reference: dict[str, Any],
) -> str | None:
    """Вернуть хеш общего исходника для двух версий одной незарезервированной работы."""

    if candidate["work_id"] != reference["work_id"]:
        return

    # В штатной очереди на работу уже выбрана одна версия. Вторая может быть
    # отложена по качеству текста, но резерв и другие причины отбора сохраняют силу.
    reasons = reference["reasons"]
    if not reasons or not TEXT_VERSION_REASONS.issuperset(reasons):
        return

    for row in (candidate, reference):
        if row.get("reserved_work_ids") != [] or row.get("reserved_reasons") != []:
            return

    digest = candidate.get("pdf_sha256")
    if not isinstance(digest, str) or reference.get("pdf_sha256") != digest:
        return

    parent = f"sha256:{digest}"
    if candidate.get("parent_artifact_id") != parent or reference.get("parent_artifact_id") != parent:
        return

    path = candidate.get("pdf_path")
    if not isinstance(path, str) or not path or path != reference.get("pdf_path"):
        return

    try:
        if sha256_file(resolve_data_path(root, path)) == digest:
            return digest

    except (ManifestError, OSError, ValueError):
        # При недоступном исходнике у пары остаётся обычное основание для проверки.
        return


def _write_packet(output: Path, files: dict[str, bytes]) -> None:
    """Создать новую подпапку и убрать созданные файлы в случае ошибки записи."""

    output.mkdir(exist_ok=False, parents=True)
    created = []

    try:
        for name, data in files.items():
            path = output / name
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)

    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        output.rmdir()
        raise


def check_text_overlap(root: Path, inventory: Path, output: Path) -> dict[str, Any]:
    """Проверить каждого кандидата со всеми доступными сверенными текстами, включая резерв."""

    if output.exists() or output.is_symlink():
        raise FileExistsError(f"Каталог результатов уже существует: {output}")

    passport = (inventory / "summary.json").read_bytes()
    summary = json.loads(passport, object_pairs_hook=object_without_duplicate_keys)

    if summary.get("format_version") != "h1-text-review-v1":
        raise ValueError("Неизвестный формат инвентаризации H1")

    inputs = summary["outputs"]
    texts = _rows(inventory / "texts.jsonl", inputs["texts.jsonl"])
    candidates = _rows(inventory / "candidates.jsonl", inputs["candidates.jsonl"])

    if candidates != {identifier: row for identifier, row in texts.items() if not row["reasons"]}:
        raise ValueError("Очередь расходится с пригодными строками инвентаризации")

    if len(candidates) != summary["review_candidates"] or len(texts) != summary["text_rows"]:
        raise ValueError("Число записей не совпадает с паспортом инвентаризации")

    signatures: dict[str, set[str]] = {}
    uncovered: dict[str, str] = {}

    for identifier, row in texts.items():
        if not row.get("normalized_text_sha256"):
            uncovered[identifier] = "no_verified_nonempty_text"
            continue

        signature = _signature(root, row)

        if signature:
            signatures[identifier] = signature
        else:
            uncovered[identifier] = "fewer_than_five_words"

    if set(candidates).intersection(uncovered):
        raise ValueError("Среди кандидатов есть тексты, для которых пятёрки слов не построены")

    pairs = []
    held: set[str] = set()
    compared = 0
    version_pairs = 0

    for left in sorted(candidates):
        for right, signature in signatures.items():
            # Каждая пара двух кандидатов встречается ровно один раз.
            if left == right or (right in candidates and right < left):
                continue

            compared += 1
            result = _overlap(signatures[left], signature)

            if result is None:
                continue

            shared_pdf = _verified_version_pdf(root, texts[left], texts[right])
            if shared_pdf is None:
                held.add(left)
                if right in candidates:
                    held.add(right)
            else:
                version_pairs += 1

            pairs.append({
                "left_artifact_record_id": left, "left_work_id": texts[left]["work_id"],
                "right_artifact_record_id": right, "right_work_id": texts[right]["work_id"],
                "relation": "same_pdf_version" if shared_pdf is not None else "overlap_requires_review",
                "shared_pdf_sha256": shared_pdf,
                "right_reasons": texts[right]["reasons"], "right_is_candidate": right in candidates, **result,
            })

    candidate_count = len(candidates)
    possible_pairs = (candidate_count * (len(signatures) - candidate_count)
                      + candidate_count * (candidate_count - 1) // 2)

    if compared != possible_pairs:
        raise RuntimeError("Не совпало число проверенных пар")

    files = {
        "review_candidates.jsonl": records_bytes(candidates[key] for key in sorted(candidates.keys() - held)),
        "pairs.jsonl": records_bytes(sorted(pairs, key=lambda pair: (pair["left_artifact_record_id"],
                                                                    pair["right_artifact_record_id"]))),
    }
    reference_reasons = Counter(reason for key in signatures for reason in texts[key].get("reserved_reasons", []))
    result = {
        "format_version": "h1-text-overlap-v2",
        "inputs": {"summary.json": sha256_bytes(passport), **inputs},
        "script_sha256": sha256_file(Path(__file__)),
        "outputs": {name: sha256_bytes(data) for name, data in files.items()},
        "algorithm": "Уникальные последовательности 5 слов, как в пилоте 08. Нижний регистр casefold, ё→е, слова [a-zа-яё0-9]+. Формулы не восстанавливались.",
        "thresholds": {"jaccard_gte": 0.50, "containment_gte": 0.70, "condition": "or"},
        "inventory_texts": len(texts), "input_candidates": candidate_count,
        "verified_comparable_texts": len(signatures), "reference_only_texts": len(signatures) - candidate_count,
        "reference_records_by_reserved_reason": dict(sorted(reference_reasons.items())),
        "uncovered_records": uncovered, "compared_unique_pairs": compared,
        "matching_pairs": len(pairs), "held_candidate_records": len(held),
        "same_pdf_version_pairs": version_pairs, "blocking_pairs": len(pairs) - version_pairs,
        "review_candidates": candidate_count - len(held),
        "scope": (
            "Совпадение с другой версией той же работы из проверенного PDF отмечено отдельно. "
            "Остальные совпадения откладывают затронутых кандидатов, в том числе при пересечении с резервом. "
            "Переводы и перефразирование могут остаться незамеченными. Кандидаты требуют дальнейшего просмотра."
        ),
    }
    files["summary.json"] = (json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    _write_packet(output, files)
    return result


def main() -> None:
    """Выполнить проверку, не меняя исходные TXT и реестры."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory-dir", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--project-root", type=Path, default=PROJECT_ROOT)
    args = parser.parse_args()
    inventory = args.inventory_dir.resolve()
    result = check_text_overlap(args.project_root.resolve(), inventory, args.output_dir or inventory / "text_overlap")
    print(f"Проверено пар: {result['compared_unique_pairs']}. Совпадений: {result['matching_pairs']}, "
          f"из них версий одного PDF: {result['same_pdf_version_pairs']}. "
          f"Отложено кандидатов: {result['held_candidate_records']}. Для просмотра: {result['review_candidates']}.")


if __name__ == "__main__":
    main()
