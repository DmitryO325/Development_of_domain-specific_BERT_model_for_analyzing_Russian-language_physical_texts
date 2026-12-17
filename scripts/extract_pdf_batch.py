"""Извлечь согласованную партию PDF по частям с сохранением результатов OCR."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
# При прямом запуске Python добавляет в путь только каталог scripts.
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.rebuild_from_pdf import (
    ExtractionInput,
    _read_pdf_settings,
    _write_jsonl_atomic,
    read_registration_holds,
    run_extraction,
)
from src.collect.pdf_text import extract_best_text_result
from src.corpus.manifests import canonical_json, sha256_bytes


def _read_rows(path: Path) -> list[dict[str, Any]]:
    """Прочитать строки локального JSONL."""

    return [json.loads(line) for line in path.read_bytes().splitlines()]


def _save(path: Path, value: Any) -> None:
    """Заменить файл целиком после успешной записи на тот же диск."""

    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write((canonical_json(value) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    temporary.replace(path)


def _worker(path: Path, digest: str, parameters: dict[str, Any]) -> None:
    """Проверить исходный PDF и прочитать его в отдельном процессе PyMuPDF."""

    if not path.resolve().is_relative_to(PROJECT_ROOT) or sha256_bytes(path.read_bytes()) != digest:
        raise ValueError(f"Исходный PDF не совпал с реестром: {path}")

    result = extract_best_text_result(path, **parameters)
    json.dump([result.text, result.method, result.readable], sys.stdout, ensure_ascii=False)


def _cached_text(
    path: Path, digest: str, parameters: dict[str, Any], directory: Path, engine: str,
) -> tuple[str, str, bool]:
    """Разрешить вычисление одного результата только одному процессу."""

    identity = sha256_bytes(canonical_json([engine, digest, parameters]).encode())
    with (directory / f"{identity}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _read_or_extract(path, digest, parameters, directory, identity)


def _read_or_extract(
    path: Path, digest: str, parameters: dict[str, Any], directory: Path, identity: str,
) -> tuple[str, str, bool]:
    """Вернуть проверенный кеш или получить текст с помощью штатного извлекателя."""

    cache = directory / f"{identity}.json"
    if cache.exists():
        try:
            value = json.loads(cache.read_bytes())
            text, method, readable = value["result"]
            if (
                value["identity"] == identity and isinstance(text, str) and readable is True
                and method in {"pdf", "pdf_ocr_layout"}
                and value["checksum"] == sha256_bytes(canonical_json(value["result"]).encode())
            ):
                return text, method, readable
        except (ValueError, KeyError, TypeError):
            pass

        print(f"Повторное извлечение из PDF после повреждения кеша {digest}", file=sys.stderr)

    try:
        completed = subprocess.run(
            [sys.executable, "-B", __file__, "--worker", str(path), digest, canonical_json(parameters)],
            check=True, stdout=subprocess.PIPE, env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        )
    except subprocess.CalledProcessError as exception:
        raise RuntimeError(f"Ошибка извлечения {path.name}, код {exception.returncode}") from exception
    result = json.loads(completed.stdout)
    text, method, readable = result
    if readable:
        _save(cache, {"identity": identity, "result": result, "checksum": sha256_bytes(canonical_json(result).encode())})

    return text, method, readable


def _engine(package: Path) -> str:
    """Связать кеш с точным решением, кодом и версиями инструментов."""

    return canonical_json([
        sha256_bytes((package / "approval.json").read_bytes()),
        sha256_bytes((PROJECT_ROOT / "src/collect/pdf_text.py").read_bytes()),
        version("PyMuPDF"), version("pytesseract"), version("pillow"),
        subprocess.check_output(["tesseract", "--version"], text=True).splitlines()[0],
    ])


def _registration_holds(package: Path) -> dict[str, str]:
    """Прочитать причины отложенной регистрации конкретных PDF этой партии."""

    if not (package / "registration_holds.json").exists():
        return {}

    digests = {row["pdf_sha256"] for row in _read_rows(package / "candidates.jsonl")}
    return read_registration_holds(package / "approval.json", digests)


def _reviewed_hold(record: dict[str, Any], by_path: dict[str, str]) -> bool:
    """Распознать отказ ровно по той причине, которую записали для исходного PDF."""

    reason = by_path.get(record["relative_path"])
    return (
        reason is not None and record["status"] == "failed"
        and record.get("error_code") == "ValueError"
        and record.get("error_detail") == f"Регистрация отложена: {reason}"
    )


def _run_part(package: Path, directory: Path, workers: int) -> int:
    """Обработать одну часть после проверки входов штатным регистратором."""

    settings_path = directory / "settings.json"
    selected = json.loads(settings_path.read_bytes())["by_pdf_sha256"]
    rows = [row for row in _read_rows(package / "candidates.jsonl") if row["pdf_sha256"] in selected]
    jobs = {}
    for row in rows:
        digest = row["pdf_sha256"]
        arguments = {
            key: value for key, value in selected[digest].items() if key != "extraction_version" and value is not None
        }
        jobs[(PROJECT_ROOT / row["pdf_path"]).resolve()] = (digest, arguments)

    engine = _engine(package)
    held = _registration_holds(package)
    cache = directory.parent / "cache"
    cache.mkdir(exist_ok=True, mode=0o700)
    futures: dict[Path, Future[tuple[str, str, bool]]] = {}
    cli = [
        str(package / "candidates.jsonl"), "--derived-storage-approval", str(package / "approval.json"),
        "--ocr-settings", str(settings_path), "--report", str(directory / "report.jsonl"),
    ]
    for digest in selected:
        cli.extend(["--pdf-sha256", digest])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        def extract(pdf_path: Path, *, text_dir: Path | None = None, **parameters: Any) -> tuple[str, str, bool]:
            """Начать обработку после проверки текущего основания каждого выбранного PDF."""

            path = pdf_path.resolve()
            if text_dir is not None or parameters != jobs[path][1]:
                raise ValueError(f"Параметры извлечения изменились для {path}")

            if jobs[path][0] in held:
                raise ValueError(f"Регистрация отложена: {held[jobs[path][0]]}")

            if not futures:
                for source, (digest, options) in jobs.items():
                    if digest not in held:
                        futures[source] = pool.submit(_cached_text, source, digest, options, cache, engine)

            return futures[path].result()

        return run_extraction(cli, extractor=extract)


def _verified_report(
    path: Path, part: list[dict[str, Any]], held_paths: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Сверить состав отчёта, родителей и файлы всех успешно извлечённых текстов."""

    rows = _read_rows(path)
    expected = {item["pdf_path"]: item for item in part}
    if len(rows) != len(expected) or {row["relative_path"] for row in rows} != set(expected):
        raise ValueError(f"Состав отчёта расходится со списком PDF: {path}")

    for row in rows:
        candidate = expected[row["relative_path"]]
        if row["status"] == "failed" and row["parent_artifact_id"] is None and row["work_id"] is None:
            continue

        if row["parent_artifact_id"] != "sha256:" + candidate["pdf_sha256"] or row["work_id"] != candidate["work_id"]:
            raise ValueError(f"Изменился исходный PDF для {row['work_id']}")

        if row["status"] in {"registered", "reused"}:
            if held_paths and row["relative_path"] in held_paths:
                raise ValueError(f"Отложенный PDF уже зарегистрирован, требуется проверка истории: {row['relative_path']}")
            text = (PROJECT_ROOT / row["artifact_path"]).read_bytes()
            if row["artifact_id"] != "sha256:" + sha256_bytes(text):
                raise ValueError(f"Не совпала сумма сохранённого TXT: {row['artifact_path']}")

    return rows


def _batch(package: Path, workers: int, chunk_size: int) -> int:
    """Регистрировать порции независимо и обновлять общий отчёт по мере выполнения."""

    candidates = package / "candidates.jsonl"
    approval = json.loads((package / "approval.json").read_bytes())
    if sha256_bytes(candidates.read_bytes()) != approval["candidate_sha256"]:
        raise ValueError("Изменился согласованный перечень PDF")

    rows = _read_rows(candidates)
    held = _registration_holds(package)
    held_paths = {row["pdf_path"]: held[row["pdf_sha256"]] for row in rows if row["pdf_sha256"] in held}
    settings_path = package / "ocr_settings.json"
    inputs = [ExtractionInput(row["pdf_path"], row["title"], row["pdf_sha256"]) for row in rows]
    _read_pdf_settings(settings_path, inputs)
    settings = json.loads(settings_path.read_bytes())["by_pdf_sha256"]
    # Сначала в реестр попадут статьи с готовым текстовым слоем.
    rows.sort(key=lambda row: settings[row["pdf_sha256"]]["try_ocr"])
    job = package / "extraction"
    job.mkdir(exist_ok=True, mode=0o700)
    report = PROJECT_ROOT / "manifests/results" / f"{package.name}.jsonl"
    report.parent.mkdir(exist_ok=True)
    completed: dict[str, dict[str, Any]] = {}
    parts = []
    with (job / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for start in range(0, len(rows), chunk_size):
            part = rows[start:start + chunk_size]
            subset = {row["pdf_sha256"]: settings[row["pdf_sha256"]] for row in part}
            identity = sha256_bytes(canonical_json([approval, subset]).encode())
            directory = job / identity
            directory.mkdir(exist_ok=True)
            _save(directory / "settings.json", {"format_version": "pdf-extraction-settings-v1", "by_pdf_sha256": subset})
            previous = directory / "report.jsonl"
            records = _verified_report(previous, part, held_paths) if previous.exists() else []
            completed.update((record["relative_path"], record) for record in records)
            parts.append((start, part, directory, records))

        for start, part, directory, records in parts:
            previous = directory / "report.jsonl"
            if not records or any(
                row["status"] not in {"registered", "reused"} and not _reviewed_hold(row, held_paths)
                for row in records
            ):
                last_report = previous.stat().st_ino if previous.exists() else None
                print(f"Обработка PDF {start + 1}–{start + len(part)} из {len(rows)}", flush=True)
                result = subprocess.run([
                    sys.executable, "-B", "-u", __file__, "--part", str(package), str(directory), str(workers),
                ], check=False)
                if result.returncode not in {0, 1} or not previous.exists() or last_report == previous.stat().st_ino:
                    raise RuntimeError(f"Обработка порции прервана, код {result.returncode}")
                records = _verified_report(previous, part, held_paths)

            completed.update((record["relative_path"], record) for record in records)
            combined = [completed[row["pdf_path"]] for row in rows if row["pdf_path"] in completed]
            _write_jsonl_atomic(report, combined)
            counts = dict(Counter(row["status"] for row in combined))
            run_status = {
                "expected": len(rows), "processed": len(combined), "statuses": counts,
                "at": datetime.now().astimezone().isoformat(), "report": str(report.relative_to(PROJECT_ROOT)),
            }
            if held_paths:
                run_status["held_after_review"] = sum(_reviewed_hold(row, held_paths) for row in combined)
            _save(package / "run_status.json", run_status)

    return int(any(row["status"] not in {"registered", "reused"} for row in completed.values()))


def main() -> int:
    """Запустить обработку партии с заданной степенью параллелизма."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="Каталог согласования со списком PDF и настройками OCR")
    parser.add_argument("--workers", type=int, default=8, help="Одновременных обработчиков PDF")
    parser.add_argument("--chunk-size", type=int, default=48, help="PDF в одной транзакции реестра")
    options = parser.parse_args()
    if min(options.workers, options.chunk_size) < 1:
        parser.error("Число обработчиков и размер порции должны быть положительными")

    return _batch(options.package.resolve(), options.workers, options.chunk_size)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        _worker(Path(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]))
    elif sys.argv[1:2] == ["--part"]:
        raise SystemExit(_run_part(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4])))
    else:
        raise SystemExit(main())
