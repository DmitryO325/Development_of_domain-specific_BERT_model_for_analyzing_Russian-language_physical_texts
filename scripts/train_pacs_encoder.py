"""Обучить классификатор PACS на автоматических метках и проверить по издательским."""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
import torch
from huggingface_hub.constants import HF_HUB_CACHE
from safetensors.torch import load_file, save_file
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits
from torch import nn
from torch.nn import functional as functional
from transformers import AutoModel, AutoTokenizer

if __package__ in (None, ""):
    # При прямом запуске из scripts Python не добавляет корень репозитория в путь импорта.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.train_pacs_baseline import GROUPS, PROJECT_ROOT, _article_text, _summary

MODEL_REVISION = "a721b6c9fdfe83582defdd74f9ad9afb667fb474"
BASE = Path(HF_HUB_CACHE) / "models--ai-forever--ruSciBERT" / "snapshots" / MODEL_REVISION
EXPECTED_WEIGHTS = "4fe0aa4316b1fedf1e213ff8688266af3ea79f8fd99884945c0be9c5984b89c1"
OUTPUT = PROJECT_ROOT / "artifacts/experiments/pacs_multilabel_20261214/encoder"
SEED = 42
MAX_LENGTH = 128
THREADS = 3
BATCH_SIZE = 24
EPOCHS = 3
BLOCK_LR = 4e-6
HEAD_LR = 2e-4
THRESHOLD = 0.5
HIDDEN_SIZE = 768


def _digest(path: Path) -> str:
    """Рассчитать контрольную сумму без загрузки всего файла в память."""

    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(path: Path, value: Any) -> None:
    """Атомарно опубликовать результат проверки или этапа обучения."""

    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _records(path: Path, *, labels: bool) -> list[dict[str, Any]]:
    """Прочитать опись статей и проверить идентификаторы, тексты и метки."""

    rows = [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]
    if not rows or len({row["work_id"] for row in rows}) != len(rows):
        raise ValueError("Работы должны иметь разные идентификаторы")
    if any(not row["title"].strip() for row in rows):
        raise ValueError("В корпусе есть статья без названия")
    if labels and any(not row["labels"] or set(row["labels"]) - set(GROUPS) for row in rows):
        raise ValueError("Обнаружена работа без названия или с некорректными метками")

    return rows


def _encoder(path: Path, *, from_mlm: bool) -> Any:
    """Прочитать все веса RoBERTa без необученного пулера и проверить результат."""

    model, report = AutoModel.from_pretrained(
        path, local_files_only=True, trust_remote_code=False, use_safetensors=not from_mlm,
        add_pooling_layer=False, output_loading_info=True,
    )
    unexpected = report.get("unexpected_keys", set())
    if from_mlm:
        unexpected = {key for key in unexpected if not key.startswith("lm_head.") and key != "roberta.embeddings.position_ids"}

    if unexpected or any(report.get(key) for key in ("missing_keys", "mismatched_keys", "error_msgs")):
        raise ValueError(f"Веса основы прочитаны не полностью: {report}")
    if model.config.model_type != "roberta" or model.config.hidden_size != HIDDEN_SIZE or model.pooler is not None or len(model.encoder.layer) != 12:
        raise ValueError("Ожидалась основа ruSciBERT без пулера")

    return model.eval()


def _encode(tokenizer: Any, texts: list[str]) -> dict[str, torch.Tensor]:
    """Токенизировать тексты с одинаковым ограничением длины во всех режимах."""

    return dict(tokenizer(texts, padding=True, truncation=True, max_length=MAX_LENGTH,
                          return_special_tokens_mask=True, return_tensors="pt"))


def _pooled(states: torch.Tensor, content_mask: torch.Tensor) -> torch.Tensor:
    """Усреднить только содержательные токены, исключив заполнители и границы."""

    weights = content_mask.to(states.dtype).unsqueeze(-1)
    if (weights.sum(dim=1) == 0).any():
        raise ValueError("После токенизации у статьи нет содержательных позиций")
    return (states * weights).sum(dim=1) / weights.sum(dim=1)


class FeatureCache:
    """Выходы предпоследнего блока, маски и средние последнего блока ruSciBERT."""

    def __init__(self, directory: Path) -> None:
        """Подключить массивы с диска в режиме чтения."""

        for name in ("hidden", "lengths", "content", "pooled"):
            setattr(self, name, np.load(directory / (name + ".npy"), mmap_mode="r"))
        self.hidden: np.ndarray
        self.lengths: np.ndarray
        self.content: np.ndarray
        self.pooled: np.ndarray

    def batch(self, indices: np.ndarray) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Собрать пакет и обрезать заполнители справа до максимума в пакете."""

        lengths = self.lengths[indices]
        width = int(lengths.max())
        states = torch.from_numpy(self.hidden[indices, :width])
        attention = torch.arange(width)[None, :] < torch.from_numpy(lengths.astype(np.int64))[:, None]
        content = torch.from_numpy(self.content[indices, :width])

        return states, attention, content


class FeatureCollection:
    """Объединить партии статей без копирования больших массивов состояний токенов."""

    def __init__(self, parts: list[FeatureCache]) -> None:
        """Сохранить границы партий и собрать компактные признаки статей."""

        self.parts = parts
        self.bounds = np.r_[0, np.cumsum([len(part.lengths) for part in parts])]
        self.lengths = np.concatenate([part.lengths for part in parts])
        self.pooled = np.concatenate([part.pooled for part in parts])

    def batch(self, indices: np.ndarray) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Сформировать пакет в порядке обучения независимо от исходной партии."""

        part_numbers = np.searchsorted(self.bounds[1:], indices, side="right")
        if np.all(part_numbers == part_numbers[0]):
            number = part_numbers[0]
            return self.parts[number].batch(indices - self.bounds[number])

        width = int(self.lengths[indices].max())
        states = torch.zeros(len(indices), width, HIDDEN_SIZE)
        attention = torch.zeros(len(indices), width, dtype=torch.bool)
        content = torch.zeros_like(attention)
        for number in np.unique(part_numbers):
            positions = np.flatnonzero(part_numbers == number)
            batch = self.parts[number].batch(indices[positions] - self.bounds[number])
            local_width = batch[0].shape[1]
            states[positions, :local_width] = batch[0]
            attention[positions, :local_width] = batch[1]
            content[positions, :local_width] = batch[2]

        return states, attention, content


def _cache(rows: list[dict[str, Any]], directory: Path, dataset_sha: str, model: Any, tokenizer: Any) -> FeatureCache:
    """Однократно записать признаки замороженного энкодера и проверить их происхождение."""

    signature = {"dataset_sha256": dataset_sha, "weights_sha256": EXPECTED_WEIGHTS, "max_length": MAX_LENGTH,
                 "torch": torch.__version__, "articles": len(rows), "dtype": "float32"}
    if (directory / "ready.json").is_file():
        if json.loads((directory / "ready.json").read_bytes()) != signature:
            raise ValueError("Локальные признаки вычислены для другого корпуса или модели")
        return FeatureCache(directory)

    directory.mkdir(exist_ok=True)
    count = len(rows)
    arrays = {}
    for name, dtype, shape in (("hidden", "float32", (count, MAX_LENGTH, HIDDEN_SIZE)),
                               ("content", "bool", (count, MAX_LENGTH)), ("lengths", "uint16", (count,)),
                               ("pooled", "float32", (count, HIDDEN_SIZE))):
        arrays[name] = np.lib.format.open_memmap(directory / (name + ".npy"), mode="w+", dtype=dtype, shape=shape)

    texts = [_article_text(row) for row in rows]
    ordered = np.argsort([len(text) for text in texts], kind="stable")
    with torch.inference_mode():
        for offset in range(0, count, 8):
            indices = ordered[offset:offset + 8]
            tokens = _encode(tokenizer, [texts[index] for index in indices])
            content = tokens["attention_mask"].bool() & ~tokens.pop("special_tokens_mask").bool()
            out = model(**tokens, output_hidden_states=True)
            width = content.shape[1]
            arrays["hidden"][indices, :width] = out.hidden_states[-2].numpy()
            arrays["content"][indices, :width] = content.numpy()
            arrays["lengths"][indices] = tokens["attention_mask"].sum(dim=1).numpy()
            arrays["pooled"][indices] = _pooled(out.last_hidden_state, content).numpy()
            if offset % 400 == 0:
                print(f"Признаки ruSciBERT: {min(offset + len(indices), count)}/{count}", flush=True)

    for array in arrays.values():
        array.flush()
    _json(directory / "ready.json", signature)
    return FeatureCache(directory)


class ClassificationHead(nn.Module):
    """Десять независимых логитов для стандартизованных признаков статьи."""

    center: torch.Tensor
    scale: torch.Tensor

    def __init__(self) -> None:
        """Создать преобразование с центром и масштабом обучающей выборки."""

        super().__init__()
        self.register_buffer("center", torch.zeros(HIDDEN_SIZE))
        self.register_buffer("scale", torch.ones(HIDDEN_SIZE))
        self.linear = nn.Linear(HIDDEN_SIZE, len(GROUPS))

    def forward(self, pooled: torch.Tensor) -> torch.Tensor:
        """Вернуть по одному логиту для каждой основной группы PACS."""

        return self.linear((pooled - self.center) / self.scale)


def _frozen_head(features: np.ndarray, targets: np.ndarray) -> ClassificationHead:
    """Подобрать линейные коэффициенты на признаках и метках обучающей выборки."""

    scaler = StandardScaler()
    standardized = scaler.fit_transform(features)
    head = ClassificationHead()
    with torch.no_grad():
        head.center.copy_(torch.from_numpy(scaler.mean_))
        head.scale.copy_(torch.from_numpy(scaler.scale_))
        for index in range(len(GROUPS)):
            column = targets[:, index]
            positives = column.sum()
            if positives == 0 or positives == len(column):
                # Сглаженная доля сохраняет конечный логит даже для отсутствующей группы.
                head.linear.weight[index].zero_()
                head.linear.bias[index].fill_(float(np.log((positives + 1) / (len(column) - positives + 1))))
                continue
            weight = np.clip(np.sqrt((len(column) - positives) / positives), 1.0, 3.0)
            classifier = LogisticRegression(C=0.05, max_iter=500, class_weight={0: 1.0, 1: weight})
            classifier.fit(standardized, column)
            if classifier.n_iter_.max() >= classifier.max_iter:
                raise ValueError(f"Логистическая регрессия не сошлась для группы {GROUPS[index]}")
            head.linear.weight[index].copy_(torch.from_numpy(classifier.coef_[0]))
            head.linear.bias[index].copy_(torch.as_tensor(classifier.intercept_[0]))

    return head.eval()


def _last_forward(block: nn.Module, head: ClassificationHead, states: torch.Tensor,
                  attention: torch.Tensor, content: torch.Tensor) -> torch.Tensor:
    """Применить обучаемый блок с той же двунаправленной маской и усреднить токены."""

    mask = torch.zeros_like(attention, dtype=states.dtype)
    mask.masked_fill_(~attention, torch.finfo(states.dtype).min)
    hidden = block(states, mask[:, None, None, :])
    return head(_pooled(hidden, content))


def _train_top(model: Any, head: ClassificationHead, cache: FeatureCollection, indices: np.ndarray,
               targets: np.ndarray, progress_path: Path) -> list[dict[str, Any]]:
    """Обучить верхний блок и линейную голову исключительно на автоматических метках."""

    model.requires_grad_(False)
    block = model.encoder.layer[-1]
    block.requires_grad_(True).train()
    head.train()
    optimizer = torch.optim.AdamW([{"params": block.parameters(), "lr": BLOCK_LR},
                                   {"params": head.parameters(), "lr": HEAD_LR}], weight_decay=0.01)
    positives = targets[indices].sum(axis=0)
    weights = torch.as_tensor(np.clip(np.sqrt((len(indices) - positives) / np.maximum(positives, 1)), 1., 3.), dtype=torch.float32)
    trainable = list(block.parameters()) + list(head.parameters())
    initial_weight = block.output.dense.weight.detach().clone()
    history = []
    rng = np.random.default_rng(SEED)

    for epoch in range(EPOCHS):
        shuffled = rng.permutation(indices)
        shuffled = shuffled[np.argsort(cache.lengths[shuffled], kind="stable")]
        batches = [shuffled[offset:offset + BATCH_SIZE] for offset in range(0, len(shuffled), BATCH_SIZE)]
        total_loss = 0.0
        for position in rng.permutation(len(batches)):
            batch = batches[position]
            states, attention, content = cache.batch(batch)
            optimizer.zero_grad(set_to_none=True)
            logits = _last_forward(block, head, states, attention, content)
            loss = functional.binary_cross_entropy_with_logits(
                logits, torch.from_numpy(targets[batch]).float(), pos_weight=weights,
            )
            if not torch.isfinite(loss):
                raise ValueError("Ошибка обучения перестала быть конечной")
            loss.backward()
            nn.utils.clip_grad_norm_(trainable, 1.0, error_if_nonfinite=True)
            optimizer.step()
            total_loss += loss.item() * len(batch)

        history.append({"epoch": epoch + 1, "updates": len(batches), "mean_train_bce": total_loss / len(indices)})
        _json(progress_path, history)
        print(f"Эпоха {epoch + 1}/{EPOCHS}. Ошибка на автоматических метках {total_loss / len(indices):.4f}", flush=True)

    if torch.equal(initial_weight, block.output.dense.weight.detach()):
        raise ValueError("Параметры верхнего блока остались прежними")
    model.eval()
    head.eval()
    return history


def _scores(cache: FeatureCache, indices: np.ndarray, block: nn.Module | None,
            head: ClassificationHead) -> np.ndarray:
    """Вычислить вероятности по сохранённым признакам в исходном порядке статей."""

    results = []
    with torch.inference_mode():
        for offset in range(0, len(indices), BATCH_SIZE):
            batch = indices[offset:offset + BATCH_SIZE]
            if block is None:
                logits = head(torch.from_numpy(cache.pooled[batch]))
            else:
                logits = _last_forward(block, head, *cache.batch(batch))
            results.append(torch.sigmoid(logits).numpy())

    return np.concatenate(results)


def _report(rows: list[dict[str, Any]], indices: np.ndarray, truth: np.ndarray,
            scores: np.ndarray, majority: tuple[str, ...], output: Path, name: str) -> dict[str, Any]:
    """Сохранить прогноз каждой статьи и измерить качество по опубликованным меткам."""

    predicted = scores >= THRESHOLD
    report = _summary(truth, predicted)
    majority_column = np.array([group in majority for group in GROUPS], dtype=np.int8)
    report["most_frequent_label_set"] = _summary(truth, np.tile(majority_column, (len(indices), 1)))
    journals = np.array([rows[index]["journal_id"] for index in indices])
    report["by_journal"] = {journal: _summary(truth[journals == journal], predicted[journals == journal])
                            for journal in sorted(set(journals))}
    with (output / (name + "_predictions.jsonl")).open("w", encoding="utf-8") as stream:
        for index, probability, vector, labels in zip(indices, scores, predicted, truth, strict=True):
            record = {"work_id": rows[index]["work_id"], "journal_id": rows[index]["journal_id"],
                      "labels": [group for group, keep in zip(GROUPS, labels, strict=True) if keep],
                      "predicted": [group for group, keep in zip(GROUPS, vector, strict=True) if keep],
                      "probabilities": probability.tolist()}
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")

    return report


def predict(checkpoint: Path, texts: list[str]) -> np.ndarray:
    """Прочитать сохранённую модель и предсказать вероятности десяти широких групп PACS."""

    if not texts or any(not text.strip() for text in texts):
        raise ValueError("Для классификации нужны непустые тексты")
    recipe = json.loads((checkpoint / "pacs.json").read_bytes())
    if recipe["groups"] != list(GROUPS) or recipe["max_length"] != MAX_LENGTH or recipe["threshold"] != THRESHOLD:
        raise ValueError("Параметры классификатора расходятся с сохранённым протоколом")

    model = _encoder(checkpoint, from_mlm=False)
    tokenizer = AutoTokenizer.from_pretrained(checkpoint, local_files_only=True)
    head = ClassificationHead()
    head.load_state_dict(load_file(checkpoint / "pacs_head.safetensors"), strict=True)
    head.eval()
    results = []

    with torch.inference_mode():
        for offset in range(0, len(texts), 8):
            tokens = _encode(tokenizer, texts[offset:offset + 8])
            content = tokens["attention_mask"].bool() & ~tokens.pop("special_tokens_mask").bool()
            pooled = _pooled(model(**tokens).last_hidden_state, content)
            results.append(torch.sigmoid(head(pooled)).numpy())
    return np.concatenate(results)


def _targets(rows: list[dict[str, Any]]) -> np.ndarray:
    """Представить исходные группы десятью двоичными столбцами в закреплённом порядке."""

    return np.array([[group in row["labels"] for group in GROUPS] for row in rows], dtype=np.int8)


def _save_classifier(model: Any, head: ClassificationHead, tokenizer: Any, output: Path, plan: dict[str, Any]) -> None:
    """Сохранить автономную основу, классификационную голову и токенизатор."""

    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        staging = Path(folder) / "classifier"
        staging.mkdir()
        model.config.id2label = {index: group for index, group in enumerate(GROUPS)}
        model.config.label2id = {group: index for index, group in enumerate(GROUPS)}
        model.config.problem_type = "multi_label_classification"
        model.save_pretrained(staging, safe_serialization=True)
        tokenizer.save_pretrained(staging)
        save_file(head.state_dict(), staging / "pacs_head.safetensors")
        topics = json.loads((PROJECT_ROOT / "notebooks/resources/pacs_topics_ru.json").read_bytes())
        _json(staging / "pacs.json", {"groups": list(GROUPS), "group_names": {code: topics[code]["name"] for code in GROUPS},
                                     "max_length": MAX_LENGTH, "threshold": THRESHOLD,
                                     "pooling": "mean_content_tokens", "training": plan})
        if output.exists():
            if any(not (output / path.name).is_file() or _digest(output / path.name) != _digest(path)
                   for path in staging.iterdir()):
                raise FileExistsError("В каталоге уже сохранена другая модель")
        else:
            staging.rename(output)


def _setup() -> None:
    """Закрепить начальные условия и ограничить расчёт тремя потоками CPU."""

    torch.set_num_threads(THREADS)
    torch.manual_seed(SEED)
    np.random.seed(SEED)
    random.seed(SEED)
    torch.use_deterministic_algorithms(True)


def run_experiment(unlabelled_path: Path, pseudo_path: Path, test_path: Path, output: Path,
                   *, extra: tuple[Path, Path] | None = None, all_suggestions: bool = False,
                   feature_directory: Path | None = None) -> dict[str, Any]:
    """Обучить классификатор на автоматической разметке и однократно оценить по издательской."""

    if len({unlabelled_path.resolve(), pseudo_path.resolve(), test_path.resolve()}) != 3:
        raise ValueError("Обучающие и тестовые записи должны быть в разных файлах")
    if (output / "metrics.json").exists():
        raise FileExistsError(f"Этот опыт уже выполнен: {output}")

    _setup()
    output.mkdir(parents=True, exist_ok=True)
    sources = [(unlabelled_path, pseudo_path)] + ([extra] if extra else [])
    parts = [_records(path, labels=False) for path, _ in sources]
    unlabelled = [row for part in parts for row in part]
    if len({row["work_id"] for row in unlabelled}) != len(unlabelled):
        raise ValueError("Одна статья повторяется в разных обучающих партиях")
    if any(row.get("labels") for row in unlabelled):
        raise ValueError("В неразмеченном корпусе присутствуют исходные метки")
    pseudo = [json.loads(line) for _, path in sources for line in path.read_bytes().splitlines() if line.strip()]
    by_id = {row["work_id"]: row for row in pseudo}
    if len(pseudo) != len(by_id) or set(by_id) != {row["work_id"] for row in unlabelled}:
        raise ValueError("Предсказания учителя должны покрывать каждую неразмеченную работу один раз")

    train_rows = []
    selected_indices = []
    label_key = "suggested_labels" if all_suggestions else "labels"
    for index, row in enumerate(unlabelled):
        suggestion = by_id[row["work_id"]]
        if not all_suggestions and suggestion["accepted"] is not True:
            continue
        labels = suggestion[label_key]
        if not labels or set(labels) - set(GROUPS):
            raise ValueError("У автоматической разметки нет поддерживаемой группы")
        train_rows.append({**row, "labels": labels})
        selected_indices.append(index)
    if not train_rows:
        raise ValueError("Учитель не принял ни одной работы")

    test_rows = _records(test_path, labels=True)
    if any(row.get("final_fit_eligible") is not False or row.get("split") != "test" for row in test_rows):
        raise ValueError("Исходные метки издателя могут использоваться только в тестовой выборке")
    for field in ("work_id", "group_id"):
        if {row[field] for row in unlabelled} & {row[field] for row in test_rows}:
            raise ValueError(f"Обнаружено пересечение неразмеченных и тестовых статей по {field}")
    if _digest(BASE / "pytorch_model.bin") != EXPECTED_WEIGHTS:
        raise ValueError("Контрольная сумма исходной ruSciBERT изменилась")

    test_sha = _digest(test_path)
    source_hashes = [{"unlabelled": _digest(unlabelled_file), "pseudo": _digest(pseudo_file)}
                     for unlabelled_file, pseudo_file in sources]
    train_sha = hashlib.sha256(json.dumps(source_hashes, sort_keys=True).encode("ascii")).hexdigest()
    manifest_path = test_path.parent / "training_inputs.json"
    manifest_sha = None
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_bytes())
        expected = [{"unlabelled": part["texts_sha256"], "pseudo": part["annotations_sha256"]}
                    for part in manifest["inputs"]]
        if (expected != source_hashes or manifest["gold_sha256"] != test_sha
                or manifest["articles" if all_suggestions else "accepted"] != len(train_rows)
                or manifest["confirmed_test_articles"] != len(test_rows)):
            raise ValueError("Исходные файлы или размеры выборок расходятся с зафиксированной описью")
        manifest_sha = _digest(manifest_path)
    plan = {"training_inputs_sha256": manifest_sha, "source_files_sha256": source_hashes, "dataset_train_sha256": train_sha, "dataset_test_sha256": test_sha, "seed": SEED,
            "model": "ai-forever/ruSciBERT", "revision": MODEL_REVISION, "initial_weights_sha256": EXPECTED_WEIGHTS,
            "training_labels": label_key, "include_low_confidence": all_suggestions, "test_labels": "publisher", "train_articles": len(train_rows),
            "test_articles": len(test_rows), "groups": list(GROUPS), "threshold": THRESHOLD,
            "max_length": MAX_LENGTH, "batch_size": BATCH_SIZE, "epochs": EPOCHS,
            "trainable_encoder_blocks": [11], "weight_decay": 0.01, "block_lr": BLOCK_LR, "head_lr": HEAD_LR,
            "head_initialization": "Покомпонентная логистическая регрессия; C=0,05; вес sqrt(N-/N+), от 1 до 3.",
            "cpu_threads": THREADS, "torch": torch.__version__}
    if (output / "protocol.json").exists() and json.loads((output / "protocol.json").read_bytes()) != plan:
        raise ValueError("Каталог занят опытом с другими параметрами")
    _json(output / "protocol.json", plan)

    model = _encoder(BASE, from_mlm=True)
    tokenizer = AutoTokenizer.from_pretrained(BASE, local_files_only=True, trust_remote_code=False)
    directories = ("unlabelled_features", "extra_features")[:len(parts)]
    feature_root = feature_directory or output
    feature_root.mkdir(parents=True, exist_ok=True)
    train_cache = FeatureCollection([
        _cache(rows, feature_root / directory, hashes["unlabelled"], model, tokenizer)
        for rows, directory, hashes in zip(parts, directories, source_hashes, strict=True)
    ])
    test_cache = _cache(test_rows, feature_root / "test_features", test_sha, model, tokenizer)
    train_indices = np.array(selected_indices, dtype=int)
    test_indices = np.arange(len(test_rows))
    targets = np.zeros((len(unlabelled), len(GROUPS)), dtype=np.int8)
    targets[train_indices] = _targets(train_rows)
    majority = Counter(tuple(sorted(set(row["labels"]))) for row in train_rows).most_common(1)[0][0]
    with threadpool_limits(limits=THREADS):
        head = _frozen_head(train_cache.pooled[train_indices], targets[train_indices])
        initial = _scores(test_cache, test_indices, None, head)
        save_file(head.state_dict(), output / "frozen_head.safetensors")
        print("Обучена линейная голова. Начинаем обучение последнего блока ruSciBERT.", flush=True)
        history = _train_top(model, head, train_cache, train_indices, targets, output / "epochs.json")

    checkpoint = output / "classifier"
    _save_classifier(model, head, tokenizer, checkpoint, plan)
    tuned = _scores(test_cache, test_indices, model.encoder.layer[-1], head)
    test_targets = _targets(test_rows)
    report = {"plan": plan, "epochs": history, "trainable_encoder_parameters":
              sum(parameter.numel() for parameter in model.encoder.layer[-1].parameters()),
              "trainable_head_parameters": sum(parameter.numel() for parameter in head.parameters()),
              "frozen": _report(test_rows, test_indices, test_targets, initial, majority, output, "frozen"),
              "finetuned": _report(test_rows, test_indices, test_targets, tuned, majority, output, "finetuned"),
              "training_support": dict(zip(GROUPS, targets.sum(axis=0).tolist(), strict=True)),
              "skipped_unlabelled": len(unlabelled) - len(train_rows)}
    for history_field in ("seen_in_mlm2946", "prior_pacs_evaluation"):
        if all(history_field in row for row in test_rows):
            prior = np.array([bool(row[history_field]) for row in test_rows])
            report["finetuned_by_" + history_field] = {
                name: _summary(test_targets[mask], tuned[mask] >= THRESHOLD)
                for name, mask in (("seen", prior), ("unseen", ~prior)) if mask.any()
            }
    sample = np.linspace(0, len(test_rows) - 1, num=min(20, len(test_rows)), dtype=int)
    reference = predict(checkpoint, [_article_text(test_rows[index]) for index in sample])
    difference = float(np.max(np.abs(reference - tuned[sample])))
    if difference > 5e-5 or not np.array_equal(reference >= THRESHOLD, tuned[sample] >= THRESHOLD):
        raise ValueError(f"После полной перезагрузки изменились прогнозы: {difference:.8f}")

    report["verification"] = {"articles": len(sample), "max_probability_difference": difference,
                              "same_thresholded_predictions": True,
                              "encoder_sha256": _digest(checkpoint / "model.safetensors"),
                              "head_sha256": _digest(checkpoint / "pacs_head.safetensors"),
                              "tokenizer_sha256": _digest(checkpoint / "tokenizer.json")}
    _json(output / "metrics.json", report)
    return report


def main() -> None:
    """Запустить обучение или классифицировать один текст с сохранённой моделью."""

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    train = commands.add_parser("train", help="Обучить классификатор на автоматических метках")
    train.add_argument("--unlabelled", type=Path, required=True)
    train.add_argument("--pseudo", type=Path, required=True)
    train.add_argument("--test", type=Path, required=True)
    train.add_argument("--extra", nargs=2, type=Path, metavar=("UNLABELLED", "PSEUDO"))
    train.add_argument("--output", type=Path, default=OUTPUT)
    train.add_argument("--all-suggestions", action="store_true", help="Использовать и неуверенные предложения учителя")
    train.add_argument("--feature-directory", type=Path, help="Каталог с заранее рассчитанными признаками")
    classify = commands.add_parser("predict", help="Предсказать группы PACS у текста")
    classify.add_argument("--model", type=Path, default=OUTPUT / "classifier")
    classify.add_argument("--text", required=True)
    args = parser.parse_args()
    if args.action == "train":
        run_experiment(args.unlabelled, args.pseudo, args.test, args.output,
                       extra=(args.extra[0], args.extra[1]) if args.extra else None,
                       all_suggestions=args.all_suggestions, feature_directory=args.feature_directory)
        return

    _setup()
    scores = predict(args.model, [args.text])[0]
    result = {"predicted": [group for group, score in zip(GROUPS, scores, strict=True) if score >= THRESHOLD],
              "probabilities": dict(zip(GROUPS, scores.tolist(), strict=True))}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
