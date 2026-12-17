"""Подготовить токены проверенного архива статей для обучения ruPhysBERT."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import tempfile
import unicodedata
import zipfile
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENTS = ROOT / "data/processed/experiments"
RELEASE = EXPERIMENTS / "h1_expansion_20261211_v1"
OUTPUT = EXPERIMENTS / "mlm_physics2946_v1/prepared"
PAYLOAD_LENGTH = 254
BATCH_SIZE = 8


def _file_sha256(path: Path) -> str:
    """Посчитать SHA-256 файла по его байтам."""

    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _normalize(raw: bytes) -> str:
    """Повторить нормализацию, использованную при подсчёте подтокенов архива H1."""

    text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    text = (
        unicodedata.normalize("NFC", text).replace("\u00a0", " ").replace("\u202f", " ")
    )
    return (
        "\n".join(line.rstrip(" \t") for line in text.split("\n")).rstrip("\n") + "\n"
    )


def _prepare(release: Path, output: Path) -> None:
    """Проверить опись и сохранить токены статей и смещения в порядке описи."""

    verification = json.loads((release / "verified_release.json").read_bytes())
    archive_path = release / "release/candidates.zip"
    manifest_path = release / "release/candidates.jsonl"
    tokenizer_path = ROOT / verification["tokenizer"]["file"]
    checksums = {}

    for path in (archive_path, manifest_path):
        relative = path.relative_to(ROOT).as_posix()
        checksums[path] = _file_sha256(path)
        if checksums[path] != verification["files"][relative]:
            raise ValueError(f"Файл отличается от проверенного выпуска: {relative}")

    tokenizer_sha256 = _file_sha256(tokenizer_path)
    if tokenizer_sha256 != verification["tokenizer"]["file_sha256"]:
        raise ValueError(
            "Токенизатор отличается от использованного при проверке корпуса."
        )

    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    manifest = manifest_path.read_bytes()
    rows = [json.loads(line) for line in manifest.splitlines()]
    total = sum(row["subtokens"] for row in rows)
    if (
        len({row["work_id"] for row in rows}) != len(rows)
        or len(rows) != verification["unique_work_ids"]
        or total != verification["subtokens"]
    ):
        raise ValueError("Число работ или объём в токенах не соответствует описи.")

    previous_receipt = output / "training_token_index.json"
    if previous_receipt.is_file():
        previous = json.loads(previous_receipt.read_bytes())
        if (
            previous.get("train_manifest_sha256") != checksums[manifest_path]
            or previous.get("train_zip_sha256") != checksums[archive_path]
            or previous.get("tokenizer_sha256") != tokenizer_sha256
        ):
            raise ValueError(f"В каталоге уже сохранены токены другого выпуска: {output}")

    with tempfile.TemporaryDirectory(dir=output) as temporary:
        directory = Path(temporary)
        ids_path = directory / "training_token_ids.npy"
        offsets_path = directory / "training_offsets.npy"
        ids = np.lib.format.open_memmap(
            ids_path, mode="w+", dtype=np.int32, shape=(total,)
        )
        offsets = np.zeros(len(rows) + 1, dtype=np.int64)
        blocks = 0

        with zipfile.ZipFile(archive_path) as archive:
            if archive.read("candidates.jsonl") != manifest:
                raise ValueError("Внутренняя и внешняя описи архива расходятся.")

            for position, row in enumerate(rows):
                raw = archive.read(row["file"])
                if hashlib.sha256(raw).hexdigest() != row["text_sha256"]:
                    raise ValueError(f"Изменилась рабочая версия {row['work_id']}")

                tokens = tokenizer.encode(_normalize(raw), add_special_tokens=False).ids
                if not tokens or len(tokens) != row["subtokens"]:
                    raise ValueError(f"Неверное число подтокенов для {row['work_id']}")

                offsets[position + 1] = offsets[position] + len(tokens)
                ids[offsets[position] : offsets[position + 1]] = tokens
                blocks += (len(tokens) + PAYLOAD_LENGTH - 1) // PAYLOAD_LENGTH

        ids.flush()
        del ids
        np.save(offsets_path, offsets, allow_pickle=False)
        result = {
            "train_manifest_sha256": checksums[manifest_path],
            "train_zip_sha256": checksums[archive_path],
            "tokenizer_sha256": tokenizer_sha256,
            "token_ids_sha256": _file_sha256(ids_path),
            "offsets_sha256": _file_sha256(offsets_path),
            "articles": len(rows),
            "subtokens": total,
            "blocks_254": blocks,
            "steps_batch_8": (blocks + BATCH_SIZE - 1) // BATCH_SIZE,
        }
        receipt = directory / "training_token_index.json"
        receipt.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

        for path in (ids_path, offsets_path, receipt):
            path.chmod(0o600)
            path.replace(output / path.name)

    print(f"Подготовлено {len(rows)} статей, {total} подтокенов, {blocks} фрагментов.")


def prepare(release: Path, output: Path) -> None:
    """Подготовить одну партию и защитить её массивы при одновременных запусках."""

    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (output / ".prepare.lock").open("a+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        _prepare(release.resolve(), output)


def main() -> None:
    """Выбрать проверенный выпуск и каталог подготовленных массивов."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, default=RELEASE, help="Каталог с verified_release.json и release/")
    parser.add_argument("--output", type=Path, help="Каталог массивов для текущего опыта")
    options = parser.parse_args()
    release = options.release.resolve()
    output = options.output or (OUTPUT if release == RELEASE else release / "prepared")
    prepare(release, output.resolve())


if __name__ == "__main__":
    main()
