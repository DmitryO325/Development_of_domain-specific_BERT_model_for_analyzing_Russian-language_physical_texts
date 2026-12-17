"""Дообучить все двенадцать блоков ruSciBERT для классификации по PACS."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import torch
from safetensors.torch import load_file
from transformers import AutoTokenizer

from scripts import train_pacs_encoder as previous
from scripts.train_pacs_baseline import _article_text, _check_features, _training_inputs, _training_rows

PACKET = previous.PROJECT_ROOT / "data/processed/experiments/pacs_multilabel_20261214_v1"
EXPERIMENTS = previous.OUTPUT.parent
INITIAL_HEAD_SHA = {
    "accepted": "4687b44b4e5168b68e35cbbb0a94e35a71b7ce1dcb213beb040d03ca9c3dd5ba",
    "all": "3c8cca0f904e7614dfee472c2f1cc8991d4a018c5a8724b7d7b6394abe3810bf",
}


def _inputs(scope: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Path, dict[str, Any]]:
    """Сверить состав выборок и начальные веса с соответствующим опытом последнего блока."""

    reference = EXPERIMENTS / ("encoder" if scope == "accepted" else "encoder_all")
    protocol_path = reference / "protocol.json"
    reference_plan = json.loads(protocol_path.read_bytes())
    inputs = PACKET / "training_inputs.json"
    manifest = json.loads(inputs.read_bytes())
    test_path = PACKET / manifest["gold"]
    training_sources, suggestions, source_report = _training_inputs(inputs, inputs, inputs)
    training = _training_rows(training_sources, suggestions, all_suggestions=scope == "all")
    test = previous._records(test_path, labels=True)
    head_path = reference / "frozen_head.safetensors"
    source_hashes = [{"unlabelled": part["texts_sha256"], "pseudo": part["annotations_sha256"]}
                     for part in source_report["inputs"]]
    train_sha = hashlib.sha256(json.dumps(source_hashes, sort_keys=True).encode("ascii")).hexdigest()

    if (source_report["manifest_sha256"] != reference_plan["training_inputs_sha256"]
            or train_sha != reference_plan["dataset_train_sha256"]
            or source_hashes != reference_plan["source_files_sha256"]
            or previous._digest(test_path) != reference_plan["dataset_test_sha256"] or manifest["gold_sha256"] != reference_plan["dataset_test_sha256"]
            or previous._digest(previous.BASE / "pytorch_model.bin") != previous.EXPECTED_WEIGHTS
            or previous._digest(head_path) != INITIAL_HEAD_SHA[scope]):
        raise ValueError("Исходные файлы или начальные веса расходятся с опытом последнего блока")

    expected = {
        "train_articles": len(training), "test_articles": len(test), "seed": previous.SEED,
        "max_length": previous.MAX_LENGTH, "epochs": previous.EPOCHS, "batch_size": previous.BATCH_SIZE,
        "groups": list(previous.GROUPS), "threshold": previous.THRESHOLD, "block_lr": previous.BLOCK_LR,
        "head_lr": previous.HEAD_LR, "include_low_confidence": scope == "all", "weight_decay": 0.01,
        "revision": previous.MODEL_REVISION, "initial_weights_sha256": previous.EXPECTED_WEIGHTS,
    }
    if any(reference_plan.get(key) != value for key, value in expected.items()):
        raise ValueError("Состав данных или параметры сравниваемых опытов различаются")

    if any(row.get("final_fit_eligible") is not False or row.get("split") != "test" for row in test):
        raise ValueError("Опубликованные группы разрешены только для оценки")
    for field in ("work_id", "group_id"):
        if {row[field] for row in training_sources.values()} & {row[field] for row in test}:
            raise ValueError(f"В тесте и обучающем корпусе обнаружены пересечения по {field}")
    for row in (*training, *test):
        _check_features(row)

    plan = {
        **expected, "model": reference_plan["model"], "reference_protocol_sha256": previous._digest(protocol_path),
        "training_inputs_sha256": reference_plan["training_inputs_sha256"],
        "dataset_train_sha256": train_sha, "dataset_test_sha256": reference_plan["dataset_test_sha256"],
        "source_files_sha256": source_hashes,
        "gold_sha256": reference_plan["dataset_test_sha256"], "initial_head_sha256": INITIAL_HEAD_SHA[scope],
        "training_labels": reference_plan["training_labels"], "trainable_encoder_blocks": list(range(12)),
        "train_embeddings": True, "dropout_enabled_blocks": [11], "train_with_publisher_labels": False,
        "pooling": "mean_content_tokens", "precision": "float32", "optimizer": "AdamW",
        "positive_weight": "clip(sqrt(Nnegative/Npositive),1,3)", "clip_grad_norm": 1.0,
    }
    return training, test, head_path, plan


class TokenizedArticles:
    """Хранить токены на CPU и передавать на устройство только текущий пакет."""

    def __init__(self, rows: list[dict[str, Any]], tokenizer: Any) -> None:
        """Токенизировать один раз в исходном порядке статей."""

        count = len(rows)
        self.ids = torch.full((count, previous.MAX_LENGTH), tokenizer.pad_token_id, dtype=torch.long)
        self.content = torch.zeros_like(self.ids, dtype=torch.bool)
        self.lengths = np.empty(count, dtype=np.int64)
        for start in range(0, count, 256):
            tokens = previous._encode(tokenizer, [_article_text(row) for row in rows[start:start + 256]])
            size, width = tokens["input_ids"].shape
            self.ids[start:start + size, :width] = tokens["input_ids"]
            self.content[start:start + size, :width] = tokens["attention_mask"].bool() & ~tokens["special_tokens_mask"].bool()
            self.lengths[start:start + size] = tokens["attention_mask"].sum(1).numpy()

        if not self.content.any(1).all():
            raise ValueError("После токенизации у статьи отсутствуют содержательные токены")

    def batch(self, indices: np.ndarray, device: torch.device) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """Обрезать заполнители до длины самого длинного текста текущего пакета."""

        lengths = self.lengths[indices]
        width = int(lengths.max())
        mask = torch.arange(width)[None, :] < torch.from_numpy(lengths)[:, None]
        return self.ids[indices, :width].to(device), mask.to(device), self.content[indices, :width].to(device)


def _batches(lengths: np.ndarray, generator: np.random.Generator) -> list[np.ndarray]:
    """Повторить перестановки и устойчивую группировку по длине из контрольного опыта."""

    indices = generator.permutation(len(lengths))
    indices = indices[np.argsort(lengths[indices], kind="stable")]
    batches = [indices[start:start + previous.BATCH_SIZE] for start in range(0, len(indices), previous.BATCH_SIZE)]
    return [batches[position] for position in generator.permutation(len(batches))]


def _forward(model: Any, head: previous.ClassificationHead, articles: TokenizedArticles,
             indices: np.ndarray, device: torch.device) -> torch.Tensor:
    """Получить логиты десяти групп по полному проходу энкодера."""

    ids, attention, content = articles.batch(indices, device)
    states = model(input_ids=ids, attention_mask=attention).last_hidden_state
    return head(previous._pooled(states, content))


def _event(directory: Path, **fields: Any) -> None:
    """Записать прогресс текущей попытки обучения."""

    row = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), **fields}
    with (directory / "progress.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def _save_epoch(path: Path, model: Any, head: previous.ClassificationHead, optimizer: torch.optim.Optimizer,
                history: list[dict[str, Any]], signature: str, device: torch.device) -> None:
    """Атомарно сохранить состояние оптимизатора, генераторов и всех весов."""

    payload = {
        "signature": signature, "model": model.state_dict(), "head": head.state_dict(),
        "optimizer": optimizer.state_dict(), "history": history, "cpu_rng": torch.get_rng_state(),
        "device_rng": torch.mps.get_rng_state() if device.type == "mps" else None,
    }
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        torch.save(payload, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _train(model: Any, head: previous.ClassificationHead, data: TokenizedArticles, targets: np.ndarray,
           device: torch.device, directory: Path, signature: str) -> list[dict[str, Any]]:
    """Обновить эмбеддинги, все блоки и голову, продолжая с последней целой эпохи."""

    # Режим eval выключает dropout, но сохраняет вычисление градиентов нижних блоков.
    model.eval().requires_grad_(True)
    model.encoder.layer[-1].train()
    head.train()
    optimizer = torch.optim.AdamW([
        {"params": model.parameters(), "lr": previous.BLOCK_LR},
        {"params": head.parameters(), "lr": previous.HEAD_LR},
    ], weight_decay=0.01)
    parameters = [*model.parameters(), *head.parameters()]
    positives = targets.sum(axis=0)
    weights = torch.as_tensor(np.clip(np.sqrt((len(targets) - positives) / np.maximum(positives, 1)), 1., 3.),
                              dtype=torch.float32, device=device)
    target = torch.as_tensor(targets, dtype=torch.float32)
    checkpoint = directory / "resume.pt"
    history: list[dict[str, Any]] = []
    if checkpoint.exists():
        saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
        if saved["signature"] != signature:
            raise ValueError("Контрольная точка принадлежит другому запуску")
        model.load_state_dict(saved["model"])
        head.load_state_dict(saved["head"])
        optimizer.load_state_dict(saved["optimizer"])
        torch.set_rng_state(saved["cpu_rng"])
        if device.type == "mps":
            torch.mps.set_rng_state(saved["device_rng"])
        history = saved["history"]
        del saved
        _event(directory, event="resumed", completed_epochs=len(history))

    generator = np.random.default_rng(previous.SEED)
    for epoch in range(previous.EPOCHS):
        batches = _batches(data.lengths, generator)
        if epoch < len(history):
            continue

        total_loss = 0.0
        started = time.monotonic()
        for step, indices in enumerate(batches, start=1):
            optimizer.zero_grad(set_to_none=True)
            logits = _forward(model, head, data, indices, device)
            loss = torch.nn.functional.binary_cross_entropy_with_logits(
                logits, target[indices].to(device), pos_weight=weights,
            )
            if not torch.isfinite(loss):
                raise ValueError("Ошибка по автоматическим меткам перестала быть конечной")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(parameters, 1.0, error_if_nonfinite=True)
            optimizer.step()
            total_loss += loss.item() * len(indices)
            if step == 1 or step % 25 == 0 or step == len(batches):
                _event(directory, event="step", epoch=epoch + 1, step=step, epoch_steps=len(batches),
                       global_step=epoch * len(batches) + step, train_bce=loss.item(),
                       elapsed_seconds=round(time.monotonic() - started, 3))

        record = {"epoch": epoch + 1, "updates": len(batches), "mean_train_bce": total_loss / len(target)}
        history.append(record)
        _save_epoch(checkpoint, model, head, optimizer, history, signature, device)
        previous._json(directory / "epochs.json", history)
        _event(directory, event="epoch_saved", **record)

    model.eval()
    head.eval()
    return history


def _evaluate(model: Any, head: previous.ClassificationHead, tokenized: TokenizedArticles,
              device: torch.device) -> np.ndarray:
    """Получить вероятности по всем тестовым текстам без вычисления градиентов."""

    scores = np.empty((len(tokenized.lengths), len(previous.GROUPS)), dtype=np.float32)
    ordered = np.argsort(tokenized.lengths, kind="stable")
    with torch.inference_mode():
        for start in range(0, len(ordered), previous.BATCH_SIZE):
            indices = ordered[start:start + previous.BATCH_SIZE]
            scores[indices] = _forward(model, head, tokenized, indices, device).sigmoid().cpu().numpy()

    return scores


def _run(scope: str, device: torch.device, threads: int, output: Path) -> dict[str, Any]:
    """Проверить источники, провести обучение и сверить сохранённый классификатор."""

    previous._setup()
    torch.set_num_threads(threads)
    if device.type == "mps":
        torch.mps.manual_seed(previous.SEED)
    training, test, head_path, plan = _inputs(scope)
    plan.update(device=device.type, cpu_threads=threads, torch=torch.__version__)
    protocol_path = output / "protocol.json"
    if protocol_path.exists() and json.loads(protocol_path.read_bytes()) != plan:
        raise ValueError("Каталог уже занят опытом с иными параметрами")
    previous._json(protocol_path, plan)
    if (output / "metrics.json").exists():
        return json.loads((output / "metrics.json").read_bytes())

    signature = previous._digest(protocol_path)
    tokenizer = AutoTokenizer.from_pretrained(previous.BASE, local_files_only=True)
    model = previous._encoder(previous.BASE, from_mlm=True).to(device)
    head = previous.ClassificationHead()
    head.load_state_dict(load_file(head_path), strict=True)
    head.to(device)
    train_tokens = TokenizedArticles(training, tokenizer)
    test_tokens = TokenizedArticles(test, tokenizer)
    _event(output, event="training", articles=len(training), device=device.type)
    history = _train(model, head, train_tokens, previous._targets(training), device, output, signature)

    scores = _evaluate(model, head, test_tokens, device)
    majority = Counter(tuple(sorted(row["labels"])) for row in training).most_common(1)[0][0]
    metrics = previous._report(test, np.arange(len(test)), previous._targets(test), scores, majority, output, "full")
    model.cpu()
    head.cpu()
    classifier_path = output / "classifier"
    previous._save_classifier(model, head, tokenizer, classifier_path, plan)
    sample = np.linspace(0, len(test) - 1, num=min(24, len(test)), dtype=int)
    reloaded = previous.predict(classifier_path, [_article_text(test[index]) for index in sample])
    difference = float(np.max(np.abs(reloaded - scores[sample])))
    if difference > 5e-4 or not np.array_equal(reloaded >= previous.THRESHOLD, scores[sample] >= previous.THRESHOLD):
        raise ValueError(f"После загрузки классификатора изменились прогнозы: {difference:.8f}")

    report = {
        "plan": plan, "epochs": history, "full": metrics,
        "trainable_encoder_parameters": sum(parameter.numel() for parameter in model.parameters()),
        "trainable_head_parameters": sum(parameter.numel() for parameter in head.parameters()),
        "verification": {"same_thresholded_predictions": True, "articles": len(sample),
                         "maximum_probability_difference": difference,
                         "predictions_sha256": previous._digest(output / "full_predictions.jsonl"),
                         "encoder_sha256": previous._digest(classifier_path / "model.safetensors"),
                         "head_sha256": previous._digest(classifier_path / "pacs_head.safetensors")},
    }
    previous._json(output / "metrics.json", report)
    _event(output, event="completed", epochs=len(history))
    return report


def run(scope: str, device_name: str, threads: int, output: Path) -> dict[str, Any]:
    """Защитить каталог от параллельной записи и запустить выбранную конфигурацию."""

    if scope not in INITIAL_HEAD_SHA or device_name not in {"cpu", "mps"} or threads < 1:
        raise ValueError("Нужны известная выборка, устройство cpu или mps и положительное число потоков")
    if device_name == "mps" and not torch.backends.mps.is_available():
        raise RuntimeError("Устройство MPS недоступно для этого процесса")
    output.mkdir(parents=True, exist_ok=True)
    with (output / "run.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run(scope, torch.device(device_name), threads, output)


def main() -> None:
    """Выбрать корпус, устройство обучения и отдельный каталог результатов."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=tuple(INITIAL_HEAD_SHA), required=True)
    parser.add_argument("--device", choices=("cpu", "mps"), required=True)
    parser.add_argument("--threads", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or EXPERIMENTS / f"full_{args.scope}"
    report = run(args.scope, args.device, args.threads, output)
    print(f"Обучено статей: {report['plan']['train_articles']}, macro-F1: {report['full']['macro_f1']:.4f}")


if __name__ == "__main__":
    main()
