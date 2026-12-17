#!/usr/bin/env python3
"""Обучить символьный TF-IDF и логистическую регрессию для широких групп PACS."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score, precision_recall_fscore_support
from sklearn.multiclass import OneVsRestClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import MultiLabelBinarizer
from threadpoolctl import threadpool_limits

GROUPS = tuple(str(number) for number in range(10))
PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKET = PROJECT_ROOT / "data/processed/experiments/pacs_multilabel_20261214_v1"
OUTPUT = PROJECT_ROOT / "artifacts/experiments/pacs_multilabel_20261214/tfidf"


def _article_text(record: dict[str, Any]) -> str:
    """Составить вход из названия и доступной аннотации в порядке чтения."""

    return "\n".join(part.strip() for part in (record["title"], record.get("abstract") or "") if part.strip())


def _summary(target: np.ndarray, predicted: np.ndarray) -> dict[str, Any]:
    """Измерить совпадение наборов меток и качество для каждой из десяти групп."""

    precision, recall, class_f1, support = precision_recall_fscore_support(
        target, predicted, average=None, zero_division=0,
    )
    return {
        "articles": len(target),
        "micro_f1": float(f1_score(target, predicted, average="micro", zero_division=0)),
        "macro_f1": float(np.mean(class_f1)),
        "macro_f1_observed": float(np.mean(class_f1[support > 0])) if np.any(support) else 0.0,
        "observed_groups": [group for group, count in zip(GROUPS, support, strict=True) if count],
        "exact_match": float(accuracy_score(target, predicted)),
        "empty_predictions": int((predicted.sum(axis=1) == 0).sum()),
        "per_class": {
            group: {"precision": float(p), "recall": float(r), "f1": float(f), "support": int(n)}
            for group, p, r, f, n in zip(GROUPS, precision, recall, class_f1, support, strict=True)
        },
    }


def _write_json(path: Path, value: object) -> None:
    """Сохранить отчёт в читаемом виде с русскими названиями."""

    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _evaluate(
    classifier: Pipeline, records: list[dict[str, Any]], binarizer: MultiLabelBinarizer,
    most_common: tuple[str, ...], predictions_path: Path,
) -> dict[str, Any]:
    """Сопоставить прогноз и частотный ориентир на одних и тех же статьях."""

    targets = binarizer.transform([row["labels"] for row in records])
    probabilities = classifier.predict_proba([_article_text(row) for row in records])
    predicted = (probabilities >= 0.5).astype(int)
    majority = binarizer.transform([most_common] * len(records))

    with predictions_path.open("w", encoding="utf-8") as stream:
        for row, labels, scores in zip(records, binarizer.inverse_transform(predicted), probabilities, strict=True):
            prediction = {
                "work_id": row["work_id"], "journal_id": row["journal_id"],
                "labels": row["labels"], "predicted": list(labels), "probabilities": scores.tolist(),
            }
            stream.write(json.dumps(prediction, ensure_ascii=False) + "\n")

    summary = _summary(targets, predicted)
    journals = np.array([row["journal_id"] for row in records])
    summary["by_journal"] = {
        journal: _summary(targets[journals == journal], predicted[journals == journal])
        for journal in sorted(set(journals))
    }
    if all("seen_in_mlm2946" in row for row in records):
        previously_unseen = np.array([not row["seen_in_mlm2946"] for row in records])
        if previously_unseen.any():
            summary["not_seen_in_mlm2946"] = _summary(targets[previously_unseen], predicted[previously_unseen])
    summary["most_frequent_label_set"] = _summary(targets, majority)
    return summary


def _fit_and_reload(
    classifier: Pipeline, records: list[dict[str, Any]], binarizer: MultiLabelBinarizer, path: Path,
) -> Pipeline:
    """Сохранить веса и проверить, что загрузка воспроизводит оценки классов."""

    texts = [_article_text(row) for row in records]
    classifier.fit(texts, binarizer.transform([row["labels"] for row in records]))
    joblib.dump({"model": classifier, "classes": list(GROUPS), "threshold": 0.5}, path, compress=1)
    restored = joblib.load(path)["model"]
    if not np.array_equal(classifier.predict_proba(texts[:12]), restored.predict_proba(texts[:12])):
        raise ValueError("Оценки классов изменились после загрузки модели")

    return restored


def _read_rows(path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    """Прочитать ровно один раз каждый идентификатор и вычислить отпечаток источника."""

    data = path.read_bytes()
    records = {}
    for line in data.splitlines():
        if not line.strip():
            continue

        record = json.loads(line)
        work_id = record["work_id"]
        if not isinstance(work_id, str) or not work_id or work_id in records:
            raise ValueError(f"В описи {path} повторяется или отсутствует идентификатор работы")

        records[work_id] = record

    if not records:
        raise ValueError(f"Опись пуста: {path}")

    return records, hashlib.sha256(data).hexdigest()


def _labels(value: Any, *, allow_empty: bool = False) -> list[str]:
    """Убедиться, что целевой набор содержит только разные допустимые классы."""

    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("Ожидается список строк с группами PACS")
    if len(set(value)) != len(value) or set(value) - set(GROUPS) or (not value and not allow_empty):
        raise ValueError("Целевой набор пуст, содержит повторы или неизвестные группы PACS")

    return sorted(value)


def _identity_keys(record: dict[str, Any]) -> set[tuple[str, str]]:
    """Учитывать идентификаторы, группы версий, точные заголовки и длинные аннотации."""

    keys = {("work", record["work_id"])}
    for field in ("group_id", "doi", "edn", "canonical_url", "source_url"):
        value = record.get(field)
        if value:
            kind = "url" if field.endswith("url") else field
            keys.add((kind, str(value).strip().rstrip("/").casefold()))
    for field in ("title", "abstract"):
        text = unicodedata.normalize("NFKC", record.get(field) or "").casefold().replace("ё", "е")
        normalized = " ".join(re.findall(r"\w+", text))
        if normalized and (field == "title" or len(normalized) >= 80):
            keys.add((field, normalized))

    return keys


def _check_features(record: dict[str, Any]) -> None:
    """Отказаться от пустого заголовка или подсказки PACS прямо во входе модели."""

    text = _article_text(record)
    code_or_heading = r"(?<!\w)(?:[PР][AА][CС][SЅ]|ГРНТИ|МРНТИ|УДК)(?!\w)|(?<!\d)\d{2}\.\d{2}\.(?:[A-Za-z]{2}|[-+−–][A-Za-z]|[A-Za-z][+−–-])(?!\w)"
    if not record["title"].strip() or re.search(code_or_heading, text, flags=re.IGNORECASE):
        raise ValueError(f"Пустое название или код классификатора во входе статьи {record['work_id']}")


def _training_rows(
    unlabelled: dict[str, dict[str, Any]], pseudo: dict[str, dict[str, Any]], *, all_suggestions: bool,
) -> list[dict[str, Any]]:
    """Подготовить псевдометки с указанным в протоколе правилом отказа."""

    if unlabelled.keys() != pseudo.keys():
        raise ValueError("Наборы идентификаторов в автоматической разметке и исходных текстах расходятся")

    rows = []
    for work_id, record in unlabelled.items():
        annotation = pseudo[work_id]
        if record.get("labels") or record.get("pacs_codes") or record.get("pacs_codes_raw"):
            raise ValueError(f"В неразмеченной описи есть опубликованные метки: {work_id}")
        if type(annotation.get("accepted")) is not bool:
            raise ValueError("У автоматического решения отсутствует признак принятия")
        labels = _labels(annotation["labels"], allow_empty=not annotation["accepted"])
        if not annotation["accepted"]:
            if labels:
                raise ValueError("У отклонённого решения заполнено поле принятых меток")

            if not all_suggestions:
                continue

        if all_suggestions:
            suggested = _labels(annotation["suggested_labels"])
            if annotation["accepted"] and suggested != labels:
                raise ValueError("Принятая псевдометка не совпадает с исходным предложением разметчика")
            labels = suggested

        _check_features(record)
        rows.append({**record, "labels": labels})

    if len(rows) < 2:
        raise ValueError("Недостаточно статей с принятыми автоматическими метками")

    return rows


def _teacher_scores(
    records: list[dict[str, Any]], path: Path, binarizer: MultiLabelBinarizer,
) -> dict[str, Any]:
    """Оценить исходные подсказки разметчика, включая отсутствие ответа."""

    decisions, digest = _read_rows(path)
    if {r["work_id"] for r in records} != decisions.keys():
        raise ValueError("Слепые ответы разметчика не покрывают тестовую выборку")

    answers = [decisions[row["work_id"]] for row in records]
    target = binarizer.transform([row["labels"] for row in records])
    predicted = binarizer.transform([_labels(answer["labels"], allow_empty=True) if answer["accepted"] else [] for answer in answers])
    suggested = binarizer.transform([_labels(answer["suggested_labels"], allow_empty=True) for answer in answers])
    accepted = np.array([bool(answer["accepted"]) for answer in answers])
    report = {
        "source_sha256": digest, "accepted": int(accepted.sum()),
        "coverage": float(accepted.mean()), "abstention_as_empty": _summary(target, predicted),
        "all_suggestions": _summary(target, suggested),
    }
    if accepted.any():
        report["accepted_only"] = _summary(target[accepted], predicted[accepted])

    return report


def _training_inputs(
    unlabelled_path: Path, pseudo_path: Path, manifest_path: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, Any]]:
    """Сверить описи и объединить непересекающиеся партии с псевдометками."""

    manifest_digest = None
    if manifest_path is None:
        pairs = [{"texts": str(unlabelled_path.resolve()), "annotations": str(pseudo_path.resolve())}]
        directory = Path.cwd()
    else:
        raw = manifest_path.read_bytes()
        manifest_digest = hashlib.sha256(raw).hexdigest()
        pairs = json.loads(raw)["inputs"]
        directory = manifest_path.parent
        if not pairs:
            raise ValueError("Закреплённая опись обучающих партий пуста")

    features: dict[str, dict[str, Any]] = {}
    annotations: dict[str, dict[str, Any]] = {}
    source_receipts = []
    for pair in pairs:
        texts_path = directory / pair["texts"]
        labels_path = directory / pair["annotations"]
        if manifest_path is not None and (
            not texts_path.resolve().is_relative_to(directory.resolve())
            or not labels_path.resolve().is_relative_to(directory.resolve())
        ):
            raise ValueError("Файл обучающей партии выходит за границы её пакета")

        if texts_path.resolve() == labels_path.resolve():
            raise ValueError("Тексты и автоматические ответы должны храниться раздельно")
        local_features, texts_digest = _read_rows(texts_path)
        local_annotations, labels_digest = _read_rows(labels_path)
        if manifest_path is not None and (pair["texts_sha256"] != texts_digest or pair["annotations_sha256"] != labels_digest):
            raise ValueError("Контрольная сумма обучающей партии отличается от закреплённой")
        if local_features.keys() != local_annotations.keys() or features.keys() & local_features.keys():
            raise ValueError("Пересечение партий или несогласованные идентификаторы автоматических ответов")

        features.update(local_features)
        annotations.update(local_annotations)
        source_receipts.append({
            "texts": str(texts_path), "texts_sha256": texts_digest, "annotations": str(labels_path),
            "annotations_sha256": labels_digest, "articles": len(local_features),
        })

    return features, annotations, {"manifest_sha256": manifest_digest, "inputs": source_receipts}


def run_experiment(
    unlabelled_path: Path, pseudo_path: Path, test_path: Path, output_dir: Path,
    *, teacher_path: Path | None = None, manifest_path: Path | None = None, all_suggestions: bool = False,
) -> dict[str, Any]:
    """Обучить классификатор на псевдометках и один раз измерить качество по издательским."""

    if len({path.resolve() for path in (unlabelled_path, pseudo_path, test_path)}) != 3:
        raise ValueError("Ожидаются три разных файла с неразмеченными статьями, псевдометками и тестом")
    if output_dir.exists():
        raise FileExistsError(f"Каталог опыта уже существует: {output_dir}")

    features, pseudo, receipts = _training_inputs(unlabelled_path, pseudo_path, manifest_path)
    if any(test_path.resolve() == Path(pair[field]).resolve() for pair in receipts["inputs"] for field in ("texts", "annotations")):
        raise ValueError("Файл теста входит в обучающую партию")
    training = _training_rows(features, pseudo, all_suggestions=all_suggestions)
    identities = {key for record in features.values() for key in _identity_keys(record)}
    if test_path.with_name("blocked.jsonl").exists():
        blocked, _ = _read_rows(test_path.with_name("blocked.jsonl"))
        if features.keys() & blocked.keys():
            raise ValueError("В неразмеченный корпус попала работа с явным или сомнительным PACS")

    label_sets = [tuple(row["labels"]) for row in training]
    most_common = Counter(label_sets).most_common(1)[0][0]
    binarizer = MultiLabelBinarizer(classes=GROUPS)
    target = binarizer.fit_transform(label_sets)
    classifier = Pipeline([
        ("tfidf", TfidfVectorizer(
            analyzer="char_wb", ngram_range=(3, 5), min_df=2, max_features=100_000, sublinear_tf=True,
        )),
        ("classifier", OneVsRestClassifier(LogisticRegression(
            C=1, class_weight="balanced", max_iter=1000, random_state=42,
        ))),
    ])
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as temporary, threadpool_limits(limits=2):
        staging = Path(temporary) / "result"
        staging.mkdir()
        weights_path = staging / "model.joblib"
        restored = _fit_and_reload(classifier, training, binarizer, weights_path)
        # Первое чтение издательских меток происходит после фиксации весов и порога.
        test, test_digest = _read_rows(test_path)
        records = list(test.values())
        for record in records:
            _check_features(record)
            _labels(record["labels"])
            if _identity_keys(record) & identities:
                raise ValueError(f"Статья из теста или её версия присутствует в неразмеченных текстах: {record['work_id']}")

        gold_summary_path = test_path.with_name("gold_summary.json")
        if gold_summary_path.is_file():
            frozen = json.loads(gold_summary_path.read_bytes())
            if frozen["file_sha256"][test_path.name] != test_digest:
                raise ValueError("Контрольная сумма теста расходится с закреплённой")

        report: dict[str, Any] = {
            "training_sources": receipts, "test_sha256": test_digest,
            "model_sha256": hashlib.sha256(weights_path.read_bytes()).hexdigest(),
            "model": "TF-IDF char_wb(3,5) и логистическая регрессия для каждой метки",
            "sklearn": sklearn.__version__, "classes": list(GROUPS), "threshold": 0.5,
            "train_articles": len(training), "excluded_for_low_confidence": len(pseudo) - len(training),
            "pseudo_abstentions": sum(not annotation["accepted"] for annotation in pseudo.values()),
            "training_policy": "all_suggestions" if all_suggestions else "accepted_only",
            "train_counts": dict(zip(GROUPS, target.sum(axis=0).tolist(), strict=True)),
            "train_label_source": "automatic_only", "features": len(classifier["tfidf"].vocabulary_),
            "most_frequent_training_label_set": list(most_common),
            "parameters": {"char_ngrams": [3, 5], "max_features": 100000, "min_df": 2, "sublinear_tf": True,
                           "C": 1.0, "max_iter": 1000, "class_weight": "balanced", "random_state": 42},
        }
        report["test"] = _evaluate(restored, records, binarizer, most_common, staging / "test.jsonl")
        if teacher_path is not None:
            report["blind_teacher"] = _teacher_scores(records, teacher_path, binarizer)
        _write_json(staging / "metrics.json", report)
        staging.rename(output_dir)
    return report


def main() -> None:
    """Принять описи неразмеченных статей, автоматических меток и внешнего теста."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unlabelled", type=Path, default=PACKET / "unlabelled.jsonl")
    parser.add_argument("--pseudo", type=Path, default=PACKET / "pseudo.jsonl")
    parser.add_argument("--test", type=Path, default=PACKET / "gold.jsonl")
    parser.add_argument("--teacher", type=Path)
    parser.add_argument("--all-suggestions", action="store_true", help="Включить также предложения с низкой уверенностью")
    parser.add_argument("--inputs", type=Path, help="Закреплённая опись всех обучающих партий")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    arguments = parser.parse_args()
    report = run_experiment(
        arguments.unlabelled, arguments.pseudo, arguments.test, arguments.output, teacher_path=arguments.teacher,
        manifest_path=arguments.inputs, all_suggestions=arguments.all_suggestions,
    )
    print(f"Обучающих статей: {report['train_articles']}. Метрики и модель: {arguments.output}")


if __name__ == "__main__":
    main()
