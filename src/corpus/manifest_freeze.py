"""Запись и проверка каталога фиксированной версии реестров."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .manifest_io import (
    DuplicateJsonKeyError,
    object_without_duplicate_keys,
    records_bytes,
    sha256_bytes,
    sorted_records_bytes,
)
from .manifest_types import FREEZE_VERSION_PATTERN, REGISTRY_FILES, FreezeResult, FrozenReport
from .schema_validation import SchemaCatalog, SchemaValidationError


def frozen_directory(manifest_dir: Path, version: str) -> Path:
    """Проверить имя версии и вернуть путь к её каталогу."""

    if not FREEZE_VERSION_PATTERN.fullmatch(version):
        raise ValueError(
            "Версия может содержать только буквы, цифры, точку, '_' и '-'"
        )

    return manifest_dir / "frozen" / version


def write_frozen_version(
    directory: Path,
    registries: dict[str, dict[str, dict[str, Any]]],
    schemas: SchemaCatalog,
) -> FreezeResult:
    """Атомарно записать проверенные реестры в новый каталог под блокировкой хранилища."""

    registry_bytes = {
        kind: sorted_records_bytes(registries[kind]) for kind in REGISTRY_FILES
    }
    registry_hashes = {
        kind: sha256_bytes(data) for kind, data in registry_bytes.items()
    }
    files = [
        {
            "path": filename,
            "sha256": registry_hashes[kind],
            "bytes": len(registry_bytes[kind]),
            "records": len(registries[kind]),
        }
        for kind, filename in REGISTRY_FILES.items()
    ]
    manifest = {
        "schema_version": "frozen-manifest-v1",
        "version": directory.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_hashes": registry_hashes,
        "files": files,
    }
    schemas.validate("frozen_manifest", manifest)
    manifest_bytes = records_bytes((manifest,))
    manifest_sha256 = sha256_bytes(manifest_bytes)
    temporary_path = Path(
        tempfile.mkdtemp(prefix=f".{directory.name}.", dir=directory.parent)
    )

    try:
        for kind, data in registry_bytes.items():
            (temporary_path / REGISTRY_FILES[kind]).write_bytes(data)

        (temporary_path / "freeze_manifest.json").write_bytes(manifest_bytes)
        (temporary_path / "freeze_manifest.sha256").write_text(
            f"{manifest_sha256}  freeze_manifest.json\n", encoding="utf-8"
        )
        os.replace(temporary_path, directory)

    finally:
        if temporary_path.exists():
            shutil.rmtree(temporary_path)

    return FreezeResult(
        version=directory.name,
        path=directory,
        files={filename: registry_hashes[kind] for kind, filename in REGISTRY_FILES.items()},
        manifest_sha256=manifest_sha256,
    )


def verify_frozen_version(directory: Path, schemas: SchemaCatalog) -> FrozenReport:
    """Сверить состав каталога, паспорт и контрольные суммы файлов версии."""

    if not directory.is_dir():
        return FrozenReport(
            version=directory.name,
            errors=(f"Замороженная версия {directory.name!r} не найдена",),
        )

    try:
        manifest_bytes = (directory / "freeze_manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes, object_pairs_hook=object_without_duplicate_keys)
        schemas.validate("frozen_manifest", manifest)

    except (
        OSError,
        json.JSONDecodeError,
        DuplicateJsonKeyError,
        SchemaValidationError,
    ) as exception:
        return FrozenReport(
            version=directory.name,
            errors=(f"Некорректный паспорт фиксации: {exception}",),
        )

    errors: list[str] = []

    if manifest["version"] != directory.name:
        errors.append("Версия в паспорте не совпадает с каталогом")

    try:
        checksum_text = (directory / "freeze_manifest.sha256").read_text(encoding="utf-8")

    except OSError as exception:
        errors.append(f"Не удалось прочитать хеш паспорта: {exception}")

    else:
        if checksum_text != f"{sha256_bytes(manifest_bytes)}  freeze_manifest.json\n":
            errors.append("Файл SHA-256 паспорта фиксации изменён")

    errors.extend(_verify_registry_files(directory, manifest))
    return FrozenReport(version=directory.name, errors=tuple(errors))


def _verify_registry_files(directory: Path, manifest: dict[str, Any]) -> list[str]:
    """Сопоставить строки паспорта с реестрами и проверить записанные байты."""

    errors: list[str] = []
    kinds_by_filename = {filename: kind for kind, filename in REGISTRY_FILES.items()}
    listed_paths = {item["path"] for item in manifest["files"]}

    if listed_paths != kinds_by_filename.keys() or len(listed_paths) != len(manifest["files"]):
        errors.append("Паспорт содержит неполный или лишний набор реестров")

    expected_names = {*kinds_by_filename, "freeze_manifest.json", "freeze_manifest.sha256"}

    if {path.name for path in directory.iterdir()} != expected_names:
        errors.append("Каталог фиксации содержит лишние или неполные файлы")

    for item in manifest["files"]:
        filename = item["path"]
        path = directory / filename
        kind = kinds_by_filename.get(filename)

        if kind is not None and manifest["snapshot_hashes"][kind] != item["sha256"]:
            errors.append(f"Хеш {filename} расходится между разделами паспорта")

        if path.parent != directory or not path.is_file() or path.is_symlink():
            errors.append(f"Файл фиксации отсутствует или небезопасен: {filename}")
            continue

        data = path.read_bytes()

        if len(data) != item["bytes"] or sha256_bytes(data) != item["sha256"]:
            errors.append(f"Файл фиксации изменён: {filename}")

    return errors
