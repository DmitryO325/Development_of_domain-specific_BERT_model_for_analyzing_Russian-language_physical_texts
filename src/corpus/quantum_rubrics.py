"""Чтение и проверка закреплённой выборки из десяти рубрик «Квантовой электроники»."""

from __future__ import annotations

import hashlib
import json
import unicodedata

from pathlib import Path
from typing import Any

import pandas as pd

PACKET_PATH = Path("data/processed/experiments/quantum_ten_rubrics_20261103_v1")
REVIEW_FILE = "protocol.json"
_CANDIDATES_FILE = "candidates.jsonl"
_ANNOTATIONS_FILE = "labels.jsonl"
_CANDIDATES_SHA256 = "955d8fbfda46b14407fdd5211af1e31ebffebb4b50f9738646bd40919a2cf176"
_ANNOTATIONS_SHA256 = "f0a2fdce270ea930abf6bfe5d5bed6cd4070e1d4502142711bacfb7b8b2c0bb2"
REVIEW_SHA256 = "85551a0febb7f334d87092b17b458f242866132bcaa2f57033c74db2b9578a59"

TEN_RUBRIC_CLASSES = {
    "Q1": "Лазеры",
    "Q2": "Управление параметрами лазерного излучения",
    "Q3": "Воздействие лазерного излучения на вещество",
    "Q4": "Физика ультрахолодных атомов и их применения",
    "Q5": "Нелинейно-оптические явления",
    "Q6": "Применения лазеров и другие вопросы квантовой электроники",
    "Q7": "Воздействие лазерного излучения на вещество. Лазерная плазма",
    "Q8": "Активные среды",
    "Q9": "Волоконные световоды",
    "Q10": "Лазерная биофотоника",
}

_REFERENCE_SPECS = {
    "quantum_rubrics_20261102": {
        "candidates_path": "data/processed/experiments/quantum_rubric_pilot_20261102_v1/candidates.jsonl",
        "candidates_sha256": "c81a4a6afbff8171d7de9d1fb58c388abff34a75ed87a5ab1b8ed9ec1d55d449",
        "annotations_path": "data/processed/experiments/quantum_rubric_pilot_20261102_v1/labels.jsonl",
        "annotations_sha256": "bd0249d03c2892a2d1a150ba48de163ca96a79d0fb522b4e520b5c9df33fb855",
    },
    "quantum_titles_expanded_20261102": {
        "candidates_path": "data/processed/experiments/quantum_titles_expanded_20261102_v1/candidates.jsonl",
        "candidates_sha256": "772cb00719285169d585537090e2cf07a513e193fc050c77bf8051b8cdafcfb5",
        "annotations_path": "data/processed/experiments/quantum_titles_expanded_20261102_v1/labels.jsonl",
        "annotations_sha256": "37c44d35b02a4cdea0497d0359053871dbf46ed8b40c3c665204a6fa50b8677d",
    },
}


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Отклонить повторяющиеся ключи вместо тихой подмены значения."""

    result: dict[str, Any] = {}

    for key, value in pairs:
        if key in result:
            raise ValueError(f"Повторяющийся ключ JSON: {key}")

        result[key] = value

    return result


def _reject_constant(value: str) -> None:
    """Отклонить нечисловые константы вне стандарта JSON."""

    raise ValueError(f"Недопустимая константа JSON: {value}")


def read_json(text: str) -> dict[str, Any]:
    """Прочитать один объект JSON со строгой проверкой ключей."""

    result = json.loads(
        text, object_pairs_hook=_json_object, parse_constant=_reject_constant
    )

    if not isinstance(result, dict):
        raise ValueError("Ожидался объект JSON.")

    return result


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Прочитать записи JSONL и сообщить номер ошибочной строки."""

    records: list[dict[str, Any]] = []

    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        try:
            records.append(read_json(line))

        except ValueError as exception:
            raise ValueError(
                f"{path.name}, строка {line_number}: {exception}"
            ) from exception

    return records


def normalize_text(text: str) -> str:
    """Нормализовать текст только для проверки точных совпадений."""

    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _prepare_dataset(
    project_root: Path,
    candidate_records: list[dict[str, Any]],
    label_records: list[dict[str, Any]],
    protocol: dict[str, Any],
) -> pd.DataFrame:
    """Проверить десять рубрик и сохранение ранее назначенных выпусков."""

    if (
        protocol.get("schema_version") != 1
        or protocol.get("experiment_kind") != "publisher_ten_rubrics"
    ):
        raise ValueError(
            "Нужен протокол версии 1 для закреплённого набора с десятью рубриками."
        )

    if (
        protocol.get("classes") != TEN_RUBRIC_CLASSES
        or protocol.get("label_source") != "publisher_section"
    ):
        raise ValueError(
            "Нужны десять утверждённых издательских рубрик без переименований."
        )

    if (
        protocol.get("formal_h2_result") is not False
        or protocol.get("human_labels_reviewed") is not False
    ):
        raise ValueError(
            "Издательские метки не являются ручной разметкой или итоговой проверкой H2."
        )

    if (
        protocol.get("candidate_snapshot_sha256") != _CANDIDATES_SHA256
        or protocol.get("annotations_sha256") != _ANNOTATIONS_SHA256
    ):
        raise ValueError("Протокол относится к другим текстам или меткам.")

    if not isinstance(protocol.get("split_policy"), dict) or not isinstance(
        protocol.get("limitations"), list
    ):
        raise ValueError("Нужны правило разделения и ограничения расширенного опыта.")

    candidates = pd.DataFrame(candidate_records)
    labels = pd.DataFrame(label_records)
    candidate_columns = {
        "candidate_id",
        "title_clean",
        "journal",
        "section",
        "source_url",
        "year",
        "volume",
        "issue",
    }
    label_columns = {"candidate_id", "label", "group_id", "split"}

    if (
        not candidate_columns.issubset(candidates.columns)
        or set(labels.columns) != label_columns
    ):
        raise ValueError("Некорректные поля расширенного набора или меток.")

    if (
        candidates.empty
        or labels.empty
        or candidates["candidate_id"].duplicated().any()
        or labels["candidate_id"].duplicated().any()
    ):
        raise ValueError("Нужны непустые записи с уникальными идентификаторами.")

    if set(candidates["candidate_id"]) != set(labels["candidate_id"]):
        raise ValueError("Каждому названию нужна ровно одна метка и запись разделения.")

    for frame, columns in (
        (
            candidates,
            ("candidate_id", "title_clean", "journal", "section", "source_url"),
        ),
        (labels, tuple(label_columns)),
    ):
        for column in columns:
            if not all(
                isinstance(value, str)
                and bool(value.strip())
                and value == value.strip()
                for value in frame[column].tolist()
            ):
                raise ValueError(
                    f"Поле {column} должно содержать непустые строки без крайних пробелов."
                )

    if set(labels["label"]) != set(TEN_RUBRIC_CLASSES) or set(labels["split"]) != {
        "train",
        "validation",
    }:
        raise ValueError("Нужны все десять издательских рубрик и обе выборки.")

    if set(candidates["journal"]) != {"Квантовая электроника"}:
        raise ValueError("Расширенный опыт ограничен журналом «Квантовая электроника».")

    for record in candidate_records:
        if record.get("language") != "ru" or "multiple_title_variants" in record.get(
            "source_review_flags", []
        ):
            raise ValueError(
                "Нужны русскоязычные названия без неоднозначных вариантов."
            )

        if any(
            type(record[field]) is not int or record[field] <= 0
            for field in ("year", "volume", "issue")
        ):
            raise ValueError(
                "Год, том и номер должны быть положительными целыми числами."
            )

        if not 1000 <= record["year"] <= 9999:
            raise ValueError("Некорректный год публикации.")

    dataset = labels.merge(
        candidates[sorted(candidate_columns)], on="candidate_id", validate="one_to_one"
    )
    dataset = dataset.rename(columns={"title_clean": "title"})

    for record in dataset.to_dict("records"):
        if record["section"] != TEN_RUBRIC_CLASSES[record["label"]]:
            raise ValueError("Метка не совпадает с издательской рубрикой.")

        if (
            record["group_id"]
            != f"quantum:{record['year']}:{record['volume']}:{record['issue']}"
        ):
            raise ValueError("Группа не соответствует выпуску статьи.")

    if (dataset.groupby("group_id")["split"].nunique() > 1).any():
        raise ValueError("Один выпуск попал в обе выборки.")

    if dataset["title"].map(normalize_text).duplicated().any():
        raise ValueError(
            "Повторяющиеся названия нельзя считать независимыми примерами."
        )

    if (
        dataset["title"]
        .str.contains(r"(?i)\b(?:УДК|UDC|PACS|ГРНТИ|МРНТИ)\s*[:;]?\s*\d", regex=True)
        .any()
    ):
        raise ValueError(
            "В названии обнаружен классификационный код — возможная подсказка."
        )

    for split_name in ("train", "validation"):
        if set(dataset.loc[dataset["split"] == split_name, "label"]) != set(
            TEN_RUBRIC_CLASSES
        ):
            raise ValueError(
                f"В выборке {split_name} представлены не все десять рубрик."
            )

    current_by_id = {
        record["candidate_id"]: record for record in dataset.to_dict("records")
    }
    current_issue_splits = dict(zip(dataset["group_id"], dataset["split"], strict=True))

    for specification in _REFERENCE_SPECS.values():
        reference_records: dict[str, list[dict[str, Any]]] = {}

        for name, path_key, hash_key in (
            ("candidates", "candidates_path", "candidates_sha256"),
            ("labels", "annotations_path", "annotations_sha256"),
        ):
            reference_path = project_root / specification[path_key]

            if (
                hashlib.sha256(reference_path.read_bytes()).hexdigest()
                != specification[hash_key]
            ):
                raise ValueError("Изменился закреплённый пакет предыдущего опыта.")

            reference_records[name] = _read_jsonl(reference_path)

        reference_candidates = {
            record["candidate_id"]: record for record in reference_records["candidates"]
        }

        for reference in reference_records["labels"]:
            if current_issue_splits.get(reference["group_id"]) != reference["split"]:
                raise ValueError(
                    "Выпуск из предыдущего опыта отсутствует или сменил выборку."
                )

            current = current_by_id.get(reference["candidate_id"])

            if current is None or any(
                current[field] != reference[field]
                for field in ("label", "group_id", "split")
            ):
                raise ValueError(
                    "Ранее использованная статья должна сохранить метку и разделение."
                )

            if (
                current["title"]
                != reference_candidates[reference["candidate_id"]]["title_clean"]
            ):
                raise ValueError("Название ранее использованной статьи изменилось.")

    if protocol.get("total_count") != len(dataset):
        raise ValueError("Число статей не соответствует закреплённому протоколу.")

    return dataset.sort_values("candidate_id").reset_index(drop=True)


def packet_input_hashes(project_root: Path) -> dict[Path, str]:
    """Вернуть пути и контрольные суммы трёх файлов выборки."""

    packet = project_root / PACKET_PATH

    return {
        packet / _CANDIDATES_FILE: _CANDIDATES_SHA256,
        packet / _ANNOTATIONS_FILE: _ANNOTATIONS_SHA256,
        packet / REVIEW_FILE: REVIEW_SHA256,
    }


def load_ten_rubric_dataset(
    project_root: Path,
) -> tuple[pd.DataFrame, dict[str, Any], list[dict[str, Any]]]:
    """Прочитать выборку, возвращая проверенную таблицу, протокол и карточки."""

    for input_path, expected_sha256 in packet_input_hashes(project_root).items():
        if not input_path.is_file():
            raise FileNotFoundError(
                f"Отсутствует файл закреплённого опыта: {input_path}."
            )

        if hashlib.sha256(input_path.read_bytes()).hexdigest() != expected_sha256:
            raise ValueError(f"Изменился закреплённый вход: {input_path.name}.")

    packet = project_root / PACKET_PATH
    review = read_json((packet / REVIEW_FILE).read_text(encoding="utf-8"))
    candidates = _read_jsonl(packet / _CANDIDATES_FILE)
    labels = _read_jsonl(packet / _ANNOTATIONS_FILE)
    dataset = _prepare_dataset(project_root, candidates, labels, review)

    return dataset, review, candidates
