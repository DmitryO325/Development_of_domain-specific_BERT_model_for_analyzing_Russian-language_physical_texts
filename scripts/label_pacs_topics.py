#!/usr/bin/env python3
"""Автоматически предложить группы PACS по тексту статьи и описаниям разделов."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import torch
from transformers import AutoModel, AutoTokenizer

ROOT = Path(__file__).resolve().parents[1]
PACKET = ROOT / "data/processed/experiments/pacs_multilabel_20261214_v1"
TOPICS = ROOT / "notebooks/resources/pacs_topics_ru.json"
WEIGHTS = ROOT / "artifacts/experiments/pacs_multilabel_20261214/teacher_weights"
REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
WEIGHTS_SHA256 = "1a55775f53449dac10a2bcbc312469fac40b96d53198c407081a831f81c98477"
GROUPS = tuple(str(number) for number in range(10))


def _digest(path: Path) -> str:
    """Посчитать контрольную сумму без копирования весов в оперативную память."""

    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _embed(texts: list[str], tokenizer: Any, model: Any) -> np.ndarray:
    """Вычислить нормированные представления E5 усреднением по непустым токенам."""

    batch = tokenizer(texts, padding=True, truncation=True, max_length=160, return_tensors="pt")
    with torch.inference_mode():
        states = model(**batch).last_hidden_state
        mask = batch["attention_mask"].unsqueeze(-1)
        means = (states * mask).sum(1) / mask.sum(1)
        return torch.nn.functional.normalize(means, dim=1).cpu().numpy()


def _predict(
    article: dict[str, str], similarities: np.ndarray, patterns: list[list[re.Pattern[str]]],
) -> dict[str, Any]:
    """Выбрать близкие разделы и отметить неопределённые ответы для проверки."""

    title = article["title"].lower().replace("ё", "е")
    body = article["abstract"].lower().replace("ё", "е")
    matches = [
        min(2, sum(2 if pattern.search(title) else int(bool(pattern.search(body))) for pattern in group))
        for group in patterns
    ]
    # Два описания уменьшают влияние случайного совпадения с единственной формулировкой.
    best_two = np.sort(similarities, axis=1)[:, -2:]
    scores = 0.7 * best_two[:, 1] + 0.3 * best_two[:, 0] + 0.008 * np.asarray(matches)
    best = int(scores.argmax())
    median = float(np.median(scores))
    spread = float(scores[best] - median)

    # Пороги выбраны до сопоставления с издательским тестом. Это разности сходства, а не вероятности.
    accepted = spread >= 0.022 or (matches[best] > 0 and spread >= 0.012)
    selected = [
        group for index, group in enumerate(GROUPS)
        if index == best or (scores[best] - scores[index] <= 0.014 and scores[index] - median >= 0.012)
    ]
    return {
        "work_id": article["work_id"], "accepted": bool(accepted),
        "labels": selected if accepted else [], "suggested_labels": selected,
        "top_group": GROUPS[best], "top_minus_median": round(spread, 6),
        "scores": dict(zip(GROUPS, scores.round(6).tolist(), strict=True)),
    }


def annotate(source: Path, destination: Path, weights: Path, topics: Path) -> None:
    """Разметить все входные идентификаторы, передавая разметчику только текст."""

    if source.resolve() == destination.resolve() or destination.exists():
        raise FileExistsError(f"Для аннотаций нужен новый файл: {destination}")
    if _digest(weights / "model.safetensors") != WEIGHTS_SHA256:
        raise ValueError("Контрольная сумма открытых весов E5 не совпадает с закреплённой версией")

    definitions = json.loads(topics.read_bytes())
    if set(definitions) != set(GROUPS) or any(len(definitions[group]["descriptions"]) != 5 for group in GROUPS):
        raise ValueError("Для десяти групп ожидаются по пять независимых описаний")
    patterns = [[re.compile(pattern) for pattern in definitions[group]["anchors"]] for group in GROUPS]
    descriptions = ["query: " + query for group in GROUPS for query in definitions[group]["descriptions"]]
    tokenizer = AutoTokenizer.from_pretrained(weights, local_files_only=True)
    model = AutoModel.from_pretrained(weights, local_files_only=True).eval()
    queries = _embed(descriptions, tokenizer, model)

    articles = []
    with source.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            articles.append({"work_id": row["work_id"], "title": row["title"], "abstract": row.get("abstract") or ""})
    if not articles or len(articles) != len({row["work_id"] for row in articles}):
        raise ValueError("Опись пуста или содержит повторяющиеся идентификаторы")

    order = sorted(range(len(articles)), key=lambda index: len(articles[index]["title"]) + len(articles[index]["abstract"]))
    predictions: dict[str, dict[str, Any]] = {}
    for start in range(0, len(order), 16):
        batch = [articles[index] for index in order[start:start + 16]]
        inputs = ["passage: " + (row["title"] + "\n" + row["abstract"]).strip() for row in batch]
        similarities = _embed(inputs, tokenizer, model) @ queries.T
        for article, values in zip(batch, similarities, strict=True):
            predictions[article["work_id"]] = _predict(article, values.reshape(10, 5), patterns)
        if start % 1600 == 0:
            print(f"Предложены темы для {len(predictions)} из {len(articles)} работ", flush=True)

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        prepared = Path(temp) / "rows.jsonl"
        with prepared.open("w", encoding="utf-8") as stream:
            for article in articles:
                stream.write(json.dumps(predictions[article["work_id"]], ensure_ascii=False) + "\n")
        report = {
            "articles": len(articles), "accepted": sum(row["accepted"] for row in predictions.values()),
            "source_sha256": _digest(source), "annotation_sha256": _digest(prepared),
            "topics_sha256": _digest(topics), "procedure_sha256": _digest(Path(__file__)),
            "model": "intfloat/multilingual-e5-small", "revision": REVISION, "weights_sha256": WEIGHTS_SHA256,
            "inputs": ["title", "abstract"], "device": "cpu",
        }
        receipt = Path(temp) / "summary.json"
        receipt.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        receipt.replace(destination.with_suffix(".summary.json"))
        os.link(prepared, destination)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main() -> None:
    """Выбрать входные статьи и выходной файл для локальной разметки."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=PACKET / "unlabelled.jsonl")
    parser.add_argument("--output", type=Path, default=PACKET / "pseudo.jsonl")
    parser.add_argument("--weights", type=Path, default=WEIGHTS)
    parser.add_argument("--topics", type=Path, default=TOPICS)
    parser.add_argument("--threads", type=int, default=3)
    arguments = parser.parse_args()
    if arguments.threads < 1:
        parser.error("Число потоков должно быть положительным")

    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    torch.set_num_threads(arguments.threads)
    annotate(arguments.source, arguments.output, arguments.weights, arguments.topics)


if __name__ == "__main__":
    main()
