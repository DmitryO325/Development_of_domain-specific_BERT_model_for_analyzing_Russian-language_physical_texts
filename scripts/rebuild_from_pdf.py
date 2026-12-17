#!/usr/bin/env python3
"""Извлечь и зарегистрировать текст из ранее зарегистрированных PDF."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Импорты проекта должны работать и при прямом запуске файла из scripts/.
sys.path.insert(0, str(PROJECT_ROOT))

from src.collect.pdf_text import (  # noqa: E402
    DEFAULT_OCR_LAYOUT,
    DEFAULT_PDF_EXTRACTION_VERSION,
    OCR_LAYOUTS,
    PdfPageExportResult,
    PdfTextExtraction,
    cyrillic_letter_ratio,
    export_pdf_pages,
    extract_best_text_result,
    pdf_extraction_version,
)
from src.corpus.derived_text_rights import (  # noqa: E402
    DerivedTextApproval,
    attach_derived_storage,
    load_derived_text_approval,
)
from src.corpus.extraction_registration import (  # noqa: E402
    find_registered_pdf_artifact,
    normalize_extraction_version,
    plan_extracted_text,
)
from src.corpus.local_registration import (  # noqa: E402
    read_local_file_registrations,
)
from src.corpus.manifest_io import object_without_duplicate_keys  # noqa: E402
from src.corpus.manifests import (  # noqa: E402
    ManifestPlan,
    ManifestStore,
    canonical_json,
    sha256_bytes,
)
from src.corpus.reviewed_text_extraction import ReviewedTextApproval  # noqa: E402

DEFAULT_EXTRACTION_VERSION = DEFAULT_PDF_EXTRACTION_VERSION
EXTRACTION_REPORT_SCHEMA_VERSION = "extraction-pilot-v2"
EXPECTED_EXTRACTION_ERRORS = (
    ImportError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)


@dataclass(frozen=True)
class ExtractionInput:
    """Путь исходного PDF и название для отчёта без изменения карточки работы."""

    relative_path: str
    title: str
    pdf_sha256: str | None = None


@dataclass(frozen=True)
class ExtractionSettings:
    """Параметры извлечения одного PDF и фактическая версия для записи TXT."""

    try_ocr: bool
    ocr_layout: str
    first_page_split_y: float | None
    column_split_x: float | None
    extraction_version: str


class ExtractionFunction(Protocol):
    """
    Базовая сигнатура функции извлечения текста из одного PDF.

    При ручной настройке макета функция также должна принимать переданные
    координаты first_page_split_y или column_split_x как именованные аргументы.
    """

    def __call__(
        self,
        pdf_path: Path,
        *,
        text_dir: Path | None = None,
        try_ocr: bool = True,
        ocr_layout: str = DEFAULT_OCR_LAYOUT,
    ) -> PdfTextExtraction | tuple[str, str, bool]:
        """Вернуть полный или совместимый результат извлечения."""

        ...


class PageExportFunction(Protocol):
    """Сигнатура функции записи готового постраничного результата."""

    def __call__(
        self,
        pdf_path: Path,
        extraction: PdfTextExtraction,
        output_dir: Path,
        *,
        extraction_version: str,
        source_pdf_path: str | None = None,
        source_pdf_sha256: str | None = None,
    ) -> PdfPageExportResult:
        """Сохранить страницы без повторного извлечения или OCR."""

        ...


def _positive_integer(value: str) -> int:
    """Разобрать положительное целое число для аргумента CLI."""

    try:
        parsed_value = int(value)

    except ValueError as exception:
        raise argparse.ArgumentTypeError("ожидается целое число") from exception

    if parsed_value <= 0:
        raise argparse.ArgumentTypeError("значение должно быть положительным")

    return parsed_value


def _pdf_sha256(value: str) -> str:
    """Проверить полный SHA-256 и привести шестнадцатеричные буквы к нижнему регистру."""

    digest = value.lower()

    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise argparse.ArgumentTypeError("SHA-256 должен содержать ровно 64 символа 0–9, a–f")

    return digest


def _positive_finite_number(value: str) -> float:
    """Разобрать конечную положительную координату в пунктах PDF."""

    try:
        parsed_value = float(value)

    except ValueError as exception:
        raise argparse.ArgumentTypeError("ожидается число") from exception

    if not math.isfinite(parsed_value) or parsed_value <= 0:
        raise argparse.ArgumentTypeError("нужно конечное положительное число")

    return parsed_value


def _build_parser(project_root: Path) -> argparse.ArgumentParser:
    """Построить интерфейс команды извлечения зарегистрированных PDF."""

    parser = argparse.ArgumentParser(
        description=(
            "Извлечение текста из зарегистрированных локальных PDF "
            "с записью производных артефактов"
        )
    )
    parser.add_argument(
        "input",
        type=Path,
        help=(
            "JSONL с карточками LocalFileRegistration либо согласованный "
            "candidates.jsonl при --derived-storage-approval"
        ),
    )
    parser.add_argument(
        "--derived-storage-approval",
        type=Path,
        help="Согласование точного списка PDF и хранения их производных TXT",
    )
    parser.add_argument(
        "--ocr-settings",
        type=Path,
        help="JSON с параметрами для каждого выбранного SHA-256 из согласованной партии",
    )
    parser.add_argument(
        "--pdf-sha256",
        type=_pdf_sha256,
        action="append",
        help=(
            "Выбрать PDF по полному SHA-256 из согласованной партии; "
            "можно повторять для разных файлов, порядок берётся из партии"
        ),
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=project_root / "manifests",
        help="Каталог рабочих JSONL-реестров",
    )
    parser.add_argument(
        "--extraction-version",
        help=(
            "Версия алгоритма извлечения и каталог в data/extracted/ "
            "(по умолчанию определяется макетом OCR rus+eng). Границы шапки "
            "и колонок добавляют суффиксы -header-<y>pt и -column-<x>pt"
        ),
    )
    parser.add_argument(
        "--ocr-layout",
        choices=OCR_LAYOUTS,
        default=DEFAULT_OCR_LAYOUT,
        help=(
            "Макет OCR: ufn — прежняя обработка УФН; single-column — "
            "страница целиком; two-column — две колонки (по умолчанию ufn)"
        ),
    )
    parser.add_argument(
        "--first-page-split-y",
        type=_positive_finite_number,
        help=(
            "Граница между шапкой и колонками первой страницы в пунктах PDF "
            "от верхнего края; только для --ocr-layout ufn с включённым OCR"
        ),
    )
    parser.add_argument(
        "--column-split-x",
        type=_positive_finite_number,
        help=(
            "Середина промежутка между колонками в пунктах PDF от левого края. "
            "Применяется на всех страницах с колонками при макете ufn или two-column"
        ),
    )
    parser.add_argument(
        "--report",
        type=Path,
        help=(
            "JSONL-отчёт пилота; по умолчанию "
            "manifests/results/<имя_входа>_<версия>_extraction.jsonl"
        ),
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="Не использовать Tesseract, если встроенный текст нечитаем",
    )
    parser.add_argument(
        "--limit",
        "-n",
        type=_positive_integer,
        help="Обработать только первые N карточек",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Проверить полный пакет без изменения реестров и отчёта",
    )
    parser.add_argument(
        "--export-pages",
        action="store_true",
        help="Сохранить отдельный чистый TXT и SHA-256 для каждой страницы",
    )
    parser.add_argument(
        "--page-output-dir",
        type=Path,
        default=project_root / "data" / "qa" / "ocr" / "page_exports",
        help="Корневой каталог постраничного экспорта",
    )

    return parser


def _project_path(path: Path, *, project_root: Path) -> Path:
    """Разрешить относительный CLI-путь от корня проекта."""

    return path if path.is_absolute() else project_root / path


def _resolve_extraction_version(
    version: str | None,
    ocr_layout: str,
    *,
    first_page_split_y: float | None = None,
    column_split_x: float | None = None,
) -> str:
    """Выбрать версию макета и сверить границы, указанные в её имени."""

    base_version = pdf_extraction_version(ocr_layout)
    default_version = pdf_extraction_version(
        ocr_layout, first_page_split_y=first_page_split_y, column_split_x=column_split_x,
    )
    if version is None:
        return normalize_extraction_version(default_version)

    extraction_version = normalize_extraction_version(version)
    reserved_versions = {
        pdf_extraction_version(layout)
        for layout in OCR_LAYOUTS
    }

    if (
        extraction_version in reserved_versions
        and extraction_version != default_version
    ):
        raise ValueError(
            f"extraction_version={extraction_version!r} относится к другому "
            "макету OCR или другим границам; "
            f"для {ocr_layout!r} используйте {default_version!r} "
            "или собственную уникальную версию"
        )

    # В названиях макетов single-column-v3 и two-column-v3 нет координаты.
    marker = re.search(r"-header-|-column-\d[\d.e+-]*pt(?=-|$)", extraction_version)
    expected_suffix = default_version.removeprefix(base_version)

    if marker is None:
        return normalize_extraction_version(extraction_version + expected_suffix)

    supplied_base = extraction_version[:marker.start()]
    supplied_suffix = extraction_version[marker.start():]

    if "-header-" in supplied_suffix and first_page_split_y is None:
        raise ValueError("Версия с границей шапки требует --first-page-split-y")

    if "-column-" in supplied_suffix and column_split_x is None:
        raise ValueError("Версия с границей колонок требует --column-split-x")

    if supplied_base in reserved_versions and supplied_base != base_version:
        raise ValueError("Версия с указанными границами относится к другому макету OCR")

    if supplied_suffix != expected_suffix:
        raise ValueError("Границы в extraction_version не совпадают с параметрами")

    return extraction_version


def _read_pdf_settings(
    path: Path,
    registrations: list[ExtractionInput],
) -> tuple[dict[str, ExtractionSettings], str]:
    """Сверить состав файла настроек и все параметры до открытия первого PDF."""

    raw = path.read_bytes()
    document = json.loads(raw, object_pairs_hook=object_without_duplicate_keys)

    if (
        not isinstance(document, dict) or set(document) != {"format_version", "by_pdf_sha256"}
        or document["format_version"] != "pdf-extraction-settings-v1"
        or not isinstance(document["by_pdf_sha256"], dict)
    ):
        raise ValueError("Неверный формат файла --ocr-settings")

    rows = document["by_pdf_sha256"]
    expected = {registration.pdf_sha256 for registration in registrations}

    if not expected or set(rows) != expected:
        raise ValueError("SHA-256 в --ocr-settings должны точно совпадать с выбранной партией PDF")

    settings = {}
    allowed = {"try_ocr", "ocr_layout", "extraction_version", "first_page_split_y", "column_split_x"}

    for digest, row in rows.items():
        if not isinstance(row, dict) or set(row) - allowed:
            raise ValueError(f"{digest}: неизвестные поля или неверный тип настроек PDF")

        try_ocr = row.get("try_ocr")
        layout = row.get("ocr_layout")
        version = row.get("extraction_version")
        split_y = row.get("first_page_split_y")
        split_x = row.get("column_split_x")

        if not isinstance(try_ocr, bool) or not isinstance(layout, str) or layout not in OCR_LAYOUTS:
            raise ValueError(f"{digest}: требуются логическое try_ocr и допустимый ocr_layout")

        if version is not None and not isinstance(version, str):
            raise ValueError(f"{digest}: extraction_version должна быть строкой")

        if not try_ocr and (split_y is not None or split_x is not None):
            raise ValueError(f"{digest}: границы допустимы только при включённом OCR")

        resolved = _resolve_extraction_version(version, layout, first_page_split_y=split_y, column_split_x=split_x)
        settings[digest] = ExtractionSettings(try_ocr, layout, split_y, split_x, resolved)

    return settings, sha256_bytes(raw)


def _default_report_path(
    input_path: Path,
    manifest_dir: Path,
    extraction_version: str,
) -> Path:
    """Разделить отчёты разных версий, сохраняя прежние результаты."""

    return (
        manifest_dir
        / "results"
        / f"{input_path.stem}_{extraction_version}_extraction.jsonl"
    )


def _unpack_extraction(
    value: PdfTextExtraction | tuple[str, str, bool],
) -> tuple[str, str, bool, PdfTextExtraction | None]:
    """Привести полный и совместимый результаты к общей форме."""

    if isinstance(value, PdfTextExtraction):
        return value.text, value.method, value.readable, value

    text, method, readable = value

    if not isinstance(text, str) or not isinstance(method, str):
        raise TypeError("Функция извлечения должна вернуть текст и метод строками")

    if not isinstance(readable, bool):
        raise TypeError("Признак читаемости должен иметь тип bool")

    return text, method, readable, None


def _page_export_directory(
    page_output_root: Path,
    *,
    source_pdf_sha256: str,
    extraction_version: str,
    extraction_method: str,
) -> Path:
    """Построить устойчивый каталог варианта для одного исходного PDF."""

    if len(source_pdf_sha256) != 64 or any(
        character not in "0123456789abcdef"
        for character in source_pdf_sha256
    ):
        raise ValueError("У исходного PDF отсутствует корректный SHA-256")

    return (
        page_output_root
        / extraction_version
        / source_pdf_sha256
        / extraction_method
    )


def _path_for_report(path: Path, *, project_root: Path) -> str:
    """Вернуть путь относительно проекта, если файл находится внутри него."""

    resolved_path = path.resolve()

    if resolved_path.is_relative_to(project_root):
        return resolved_path.relative_to(project_root).as_posix()

    return resolved_path.as_posix()


def _export_pages_for_pdf(
    pdf_path: Path,
    extraction: PdfTextExtraction,
    parent_artifact: dict[str, Any],
    *,
    page_output_root: Path,
    extraction_version: str,
    page_exporter: PageExportFunction,
) -> PdfPageExportResult:
    """Сохранить постраничный результат в каталоге исходника и варианта."""

    source_pdf_path = parent_artifact.get("path")
    source_pdf_sha256 = parent_artifact.get("sha256")

    if not isinstance(source_pdf_path, str) or not source_pdf_path:
        raise ValueError("У исходного PDF отсутствует путь в реестре")

    if not isinstance(source_pdf_sha256, str):
        raise ValueError("У исходного PDF отсутствует SHA-256 в реестре")

    output_dir = _page_export_directory(
        page_output_root,
        source_pdf_sha256=source_pdf_sha256,
        extraction_version=extraction_version,
        extraction_method=extraction.method,
    )

    return page_exporter(
        pdf_path,
        extraction,
        output_dir,
        extraction_version=extraction_version,
        source_pdf_path=source_pdf_path,
        source_pdf_sha256=source_pdf_sha256,
    )


def _combine_plans(plans: list[ManifestPlan]) -> ManifestPlan:
    """Объединить независимые текстовые артефакты в один атомарный пакет."""

    combined = ManifestPlan()

    for plan in plans:
        combined.rights.extend(plan.rights)
        combined.condition_fulfilments.extend(plan.condition_fulfilments)
        combined.artifacts.extend(plan.artifacts)
        combined.blobs.extend(plan.blobs)
        combined.artifact_update_reasons.update(plan.artifact_update_reasons)

    return combined


def _validate_unique_registrations(
    registrations: list[ExtractionInput],
    *,
    project_root: Path,
) -> None:
    """Отклонить повторную карточку одного PDF до запуска извлечения."""

    seen_paths: set[Path] = set()

    for registration in registrations:
        path = Path(registration.relative_path)
        normalized_path = (
            path.resolve()
            if path.is_absolute()
            else (project_root / path).resolve()
        )

        if normalized_path in seen_paths:
            raise ValueError(
                "Файл карточек содержит повторный relative_path="
                f"{registration.relative_path!r}"
            )

        seen_paths.add(normalized_path)


def _select_pdf_registrations(
    registrations: list[ExtractionInput],
    selected_sha256: list[str],
) -> list[ExtractionInput]:
    """Выбрать точное подмножество согласованных PDF в исходном порядке партии."""

    selected = set(selected_sha256)

    if len(selected) != len(selected_sha256):
        raise ValueError("Повторный --pdf-sha256: каждый PDF укажите только один раз")

    available = {registration.pdf_sha256 for registration in registrations}
    missing = selected - available

    if missing:
        raise ValueError(
            "SHA-256 отсутствует в согласованной партии: " + ", ".join(sorted(missing))
        )

    return [
        registration for registration in registrations
        if registration.pdf_sha256 in selected
    ]


def _remember_artifact(
    artifacts: list[dict[str, Any]],
    candidate: dict[str, Any],
) -> None:
    """Заменить известную проекцию артефакта или добавить новую."""

    for index, artifact in enumerate(artifacts):
        if artifact.get("artifact_id") == candidate["artifact_id"]:
            artifacts[index] = candidate
            return

    artifacts.append(candidate)


def _saved_extraction(
    child: dict[str, Any], *, project_root: Path,
) -> tuple[str, str, bool]:
    """Прочитать прежний результат той же версии только при совпадении байтов."""

    path = (project_root / child["path"]).resolve()

    if not path.is_relative_to(project_root / "data" / "extracted"):
        raise ValueError("Сохранённый TXT находится за пределами каталога извлечения")

    payload = path.read_bytes()

    if len(payload) != child["bytes"] or sha256_bytes(payload) != child["sha256"]:
        raise ValueError("Содержимое ранее извлечённого TXT изменилось")

    return payload.decode("utf-8"), child["extraction_method"], True


def _tesseract_version() -> str:
    """Вернуть краткую версию фактически используемого Tesseract."""

    try:
        import pytesseract

    except ImportError as exception:
        raise ImportError("Установите: pip install pytesseract") from exception

    version = str(pytesseract.get_tesseract_version()).splitlines()[0].strip()

    if not version:
        raise RuntimeError("Не удалось определить версию Tesseract")

    return version


def _report_record(
    registration: ExtractionInput,
    *,
    settings: ExtractionSettings,
    extracted_at: str,
    status: str,
    parent_artifact: dict[str, Any] | None = None,
    text: str = "",
    extraction_method: str | None = None,
    ocr_attempted: bool = False,
    ocr_version: str | None = None,
    automatic_readability: bool | None = None,
    text_artifact: dict[str, Any] | None = None,
    reused: bool = False,
    page_export_manifest_path: str | None = None,
    page_exported_pages: int | None = None,
    exception: Exception | None = None,
) -> dict[str, Any]:
    """Собрать одну строку локального отчёта о качестве извлечения."""

    if automatic_readability is None:
        readability_status = "not_evaluated"

    elif automatic_readability:
        readability_status = "passed"

    else:
        readability_status = "failed"

    if text_artifact:
        ocr_method = text_artifact.get("ocr_method")

    elif ocr_attempted:
        ocr_method = "tesseract"

    else:
        ocr_method = None

    record: dict[str, Any] = {
        "schema_version": EXTRACTION_REPORT_SCHEMA_VERSION,
        "extracted_at": extracted_at,
        "relative_path": registration.relative_path,
        "title": registration.title,
        "work_id": parent_artifact.get("work_id") if parent_artifact else None,
        "parent_artifact_id": (
            parent_artifact.get("artifact_id") if parent_artifact else None
        ),
        "extraction_method": extraction_method,
        "extraction_version": (
            text_artifact.get("extraction_version")
            if text_artifact
            else settings.extraction_version
        ),
        "ocr_method": ocr_method,
        "ocr_version": (
            text_artifact.get("ocr_version") if text_artifact else ocr_version
        ),
        "ocr_attempted": ocr_attempted,
        "try_ocr": settings.try_ocr,
        "ocr_layout": settings.ocr_layout,
        "first_page_split_y": settings.first_page_split_y,
        "column_split_x": settings.column_split_x,
        "characters": len(text),
        "words": len(text.split()),
        "cyrillic_letter_ratio": cyrillic_letter_ratio(text),
        "automatic_readability": readability_status,
        "artifact_id": text_artifact.get("artifact_id") if text_artifact else None,
        "artifact_path": text_artifact.get("path") if text_artifact else None,
        "artifact_reused": reused,
        "status": status,
        "review_status": "pending" if text_artifact else "not_available",
        "error_code": type(exception).__name__ if exception else None,
        "error_detail": str(exception) if exception else None,
    }

    if page_export_manifest_path is not None:
        record["page_export_manifest_path"] = page_export_manifest_path
        record["page_exported_pages"] = page_exported_pages

    return record


def _write_jsonl_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    """Атомарно заменить локальный JSONL-отчёт полным результатом запуска."""

    path.parent.mkdir(parents=True, exist_ok=True)
    data = "".join(f"{canonical_json(record)}\n" for record in records).encode(
        "utf-8"
    )
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
    )

    try:
        with os.fdopen(file_descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temporary_name, path)

    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def _print_commit_result(result: Any) -> None:
    """Вывести счётчики предварительной проверки или записи реестров."""

    action = "Предварительная проверка" if result.dry_run else "Регистрация"
    print(f"{action} завершена.")

    for label, counts in (
        ("Добавлено", result.inserted),
        ("Обновлено", result.updated),
        ("Без изменений", result.unchanged),
    ):
        nonzero = [
            f"{kind}={count}"
            for kind, count in sorted(counts.items())
            if count
        ]

        if nonzero:
            print(f"{label}: {', '.join(nonzero)}")

    print(
        "Файлы пакета (тексты и свидетельства): "
        f"новых={result.written_blobs}, "
        f"без изменений={result.unchanged_blobs}"
    )


def read_registration_holds(approval_path: Path, candidate_digests: set[str]) -> dict[str, str]:
    """Прочитать причины отложения только для известных PDF этого согласования."""

    path = approval_path.parent / "registration_holds.json"
    if not path.exists():
        return {}

    record = json.loads(path.read_bytes(), object_pairs_hook=object_without_duplicate_keys)
    if not isinstance(record, dict) or record.get("approval_sha256") != sha256_bytes(approval_path.read_bytes()):
        raise ValueError("Список отложенных PDF относится к другому согласованию")

    reasons = record.get("by_pdf_sha256")
    if not isinstance(reasons, dict) or set(reasons) - candidate_digests or any(
        not isinstance(reason, str) or not reason.strip() for reason in reasons.values()
    ):
        raise ValueError("В перечне отложенных PDF нужен SHA-256 исходника и причина")

    return reasons


def run_extraction(
    arguments: list[str] | None = None,
    *,
    project_root: Path = PROJECT_ROOT,
    schema_dir: Path | None = None,
    extractor: ExtractionFunction = extract_best_text_result,
    page_exporter: PageExportFunction = export_pdf_pages,
    ocr_version_resolver: Callable[[], str] = _tesseract_version,
) -> int:
    """Извлечь пакет PDF, зарегистрировать тексты и записать отчёт."""

    root = project_root.resolve()
    # Явный --ocr-layout ufn конфликтует с файлом настроек, а значение по умолчанию допустимо.
    options = _build_parser(root).parse_args(arguments, namespace=argparse.Namespace(ocr_layout=None))

    if options.pdf_sha256 and options.derived_storage_approval is None:
        raise ValueError("--pdf-sha256 требует --derived-storage-approval")

    if options.ocr_settings is not None:
        if options.derived_storage_approval is None:
            raise ValueError("--ocr-settings требует --derived-storage-approval")

        if (options.ocr_layout is not None or options.no_ocr or options.extraction_version is not None
                or options.first_page_split_y is not None or options.column_split_x is not None):
            raise ValueError("--ocr-settings несовместим с общими параметрами извлечения")

    if options.first_page_split_y is not None and options.no_ocr:
        raise ValueError("--first-page-split-y нельзя использовать с --no-ocr")

    if options.column_split_x is not None and options.no_ocr:
        raise ValueError("--column-split-x нельзя использовать с --no-ocr")

    global_layout = options.ocr_layout or DEFAULT_OCR_LAYOUT
    global_version = _resolve_extraction_version(
        options.extraction_version,
        global_layout,
        first_page_split_y=options.first_page_split_y,
        column_split_x=options.column_split_x,
    )
    default_settings = ExtractionSettings(
        not options.no_ocr, global_layout, options.first_page_split_y, options.column_split_x, global_version,
    )
    input_path = _project_path(options.input, project_root=root).resolve()
    manifest_dir = _project_path(options.manifest_dir, project_root=root).resolve()
    schema_directory = (
        schema_dir.resolve()
        if schema_dir is not None
        else root / "manifests" / "schemas"
    )
    page_output_root = _project_path(
        options.page_output_dir,
        project_root=root,
    ).resolve()
    scope: DerivedTextApproval | None = None
    held: dict[str, str] = {}

    if options.derived_storage_approval is not None:
        if options.export_pages:
            raise ValueError(
                "Согласование производного TXT не включает --export-pages: "
                "для отдельных файлов страниц нужны собственные основания"
            )

        approval_path = _project_path(options.derived_storage_approval, project_root=root)
        scope = load_derived_text_approval(approval_path, project_root=root)
        held = read_registration_holds(approval_path, {row["pdf_sha256"] for row in scope.candidates})

        if input_path != (root / scope.approval["candidate_file"]).resolve():
            raise ValueError("Вход должен быть списком PDF из согласованной партии")

        registrations = [
            ExtractionInput(
                candidate["pdf_path"], candidate["title"], candidate["pdf_sha256"],
            )
            for candidate in scope.candidates
        ]

    else:
        registrations = [
            ExtractionInput(record.relative_path, record.title)
            for record in read_local_file_registrations(input_path)
        ]

    if options.pdf_sha256:
        registrations = _select_pdf_registrations(registrations, options.pdf_sha256)

    if options.limit is not None:
        registrations = registrations[: options.limit]

    pdf_settings: dict[str, ExtractionSettings] = {}
    report_version = global_version

    if options.ocr_settings is not None:
        settings_path = _project_path(options.ocr_settings, project_root=root)
        pdf_settings, settings_sha256 = _read_pdf_settings(settings_path, registrations)
        report_version = f"settings-{settings_sha256}"

    report_path = (
        _project_path(options.report, project_root=root).resolve() if options.report is not None
        else _default_report_path(input_path, manifest_dir, report_version)
    )

    _validate_unique_registrations(registrations, project_root=root)

    store = ManifestStore(
        project_root=root,
        manifest_dir=manifest_dir,
        schema_dir=schema_directory,
    )
    expected_snapshot_hashes = None if isinstance(scope, ReviewedTextApproval) else store.snapshot_hashes()
    known_artifacts = store.records("artifacts")
    reviewed_inputs = scope.commit_inputs(store, known_artifacts) if isinstance(scope, ReviewedTextApproval) else None
    pdfs_by_path: dict[str, list[dict[str, Any]]] = {}
    texts_by_version: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for artifact in known_artifacts:
        if artifact["representation"] == "pdf":
            pdfs_by_path.setdefault(artifact["path"], []).append(artifact)
        elif artifact["representation"] in {"plain_text", "ocr_text"}:
            identity = (artifact["parent_artifact_id"], artifact["extraction_version"])
            texts_by_version.setdefault(identity, []).append(artifact)

    parents_with_text = {parent for parent, _ in texts_by_version} if held else set()
    extracted_at = datetime.now().astimezone().isoformat(timespec="microseconds")

    def checked_pdf(registration: ExtractionInput) -> dict[str, Any]:
        """Сверить файл с индексом исходного снимка и применимым согласованием."""

        normalized = (root / registration.relative_path).resolve().relative_to(root).as_posix()
        parent = find_registered_pdf_artifact(
            store, registration.relative_path, project_root=root,
            matching_records=pdfs_by_path.get(normalized, ()), scope=scope, at=extracted_at,
        )

        if scope is not None and parent["acquisition_status"] != "recorded":
            scope.validate_parent(parent, store=store, at=extracted_at)

        return parent

    if scope is not None:
        # Проверяем всю выбранную партию до OCR, а не после создания её текстов.
        for registration in registrations:
            checked_pdf(registration)

    plans: list[ManifestPlan] = []
    report_records: list[dict[str, Any]] = []
    failed_count = 0
    unreadable_count = 0

    for record_index, registration in enumerate(registrations, start=1):
        settings = pdf_settings[registration.pdf_sha256] if pdf_settings and registration.pdf_sha256 else default_settings
        extraction_version = settings.extraction_version
        print(
            f"[{record_index}/{len(registrations)}] "
            f"{Path(registration.relative_path).name}"
        )
        parent_artifact: dict[str, Any] | None = None
        text = ""
        extraction_method: str | None = None
        ocr_attempted = False
        ocr_version: str | None = None
        automatic_readability: bool | None = None
        page_export_manifest_path: str | None = None
        page_exported_pages: int | None = None

        try:
            parent_artifact = checked_pdf(registration)
            if parent_artifact["sha256"] in held:
                if parent_artifact["artifact_id"] in parents_with_text:
                    raise ValueError(
                        f"Отложенный PDF уже зарегистрирован, требуется проверка истории: {registration.relative_path}"
                    )
                raise ValueError(f"Регистрация отложена: {held[parent_artifact['sha256']]}")

            pdf_path = root / parent_artifact["path"]
            extraction_parameters: dict[str, Any] = {}

            # Прежние функции извлечения могут принимать только базовые параметры OCR.
            if settings.first_page_split_y is not None:
                extraction_parameters["first_page_split_y"] = settings.first_page_split_y

            if settings.column_split_x is not None:
                extraction_parameters["column_split_x"] = settings.column_split_x

            previous = texts_by_version.get((parent_artifact["artifact_id"], extraction_version), [])
            saved = previous[0] if (
                scope is not None and scope.reviews_recorded_pdf is True
                and parent_artifact.get("acquisition_status") == "recorded" and len(previous) == 1
                and (settings.try_ocr or previous[0]["extraction_method"] != "pdf_ocr_layout")
            ) else None

            extraction_value: PdfTextExtraction | tuple[str, str, bool]
            if saved is not None:
                extraction_value = _saved_extraction(saved, project_root=root)
            else:
                extraction_value = extractor(
                    pdf_path, text_dir=None, try_ocr=settings.try_ocr,
                    ocr_layout=settings.ocr_layout, **extraction_parameters,
                )
            (
                text,
                extraction_method,
                readable,
                page_extraction,
            ) = _unpack_extraction(extraction_value)
            if not settings.try_ocr and extraction_method == "pdf_ocr_layout":
                raise ValueError("Извлекатель вернул OCR-текст при отключённом OCR")

            automatic_readability = readable
            ocr_attempted = saved is None and (
                extraction_method == "pdf_ocr_layout"
                or (extraction_method == "pdf_unreadable" and settings.try_ocr)
            )
            if saved is not None:
                ocr_version = saved["ocr_version"]
            elif ocr_attempted:
                ocr_version = ocr_version_resolver()

            if options.export_pages:
                if page_extraction is None:
                    raise RuntimeError(
                        "Постраничный экспорт требует полного результата "
                        "PdfTextExtraction"
                    )

                if options.dry_run:
                    with tempfile.TemporaryDirectory(
                        prefix="ruphysbert-page-export-"
                    ) as temporary_directory:
                        page_export = _export_pages_for_pdf(
                            pdf_path,
                            page_extraction,
                            parent_artifact,
                            page_output_root=Path(temporary_directory),
                            extraction_version=extraction_version,
                            page_exporter=page_exporter,
                        )

                    export_description = "проверен без записи"

                else:
                    page_export = _export_pages_for_pdf(
                        pdf_path,
                        page_extraction,
                        parent_artifact,
                        page_output_root=page_output_root,
                        extraction_version=extraction_version,
                        page_exporter=page_exporter,
                    )
                    page_export_manifest_path = _path_for_report(
                        page_export.manifest_path,
                        project_root=root,
                    )
                    export_description = page_export_manifest_path

                page_exported_pages = len(page_export.pages)
                print(
                    "  постраничный экспорт: "
                    f"{page_exported_pages} стр. → "
                    f"{export_description}"
                )

            if not readable:
                unreadable_count += 1
                report_records.append(
                    _report_record(
                        registration,
                        extracted_at=extracted_at,
                        status="not_registered_unreadable",
                        parent_artifact=parent_artifact,
                        text=text,
                        extraction_method=extraction_method,
                        settings=settings,
                        ocr_attempted=ocr_attempted,
                        ocr_version=ocr_version,
                        automatic_readability=False,
                        page_export_manifest_path=page_export_manifest_path,
                        page_exported_pages=page_exported_pages,
                    )
                )
                print(
                    "  не зарегистрирован: автоматическая проверка "
                    f"не пройдена [{extraction_method}, {len(text)} симв.]"
                )
                continue

            # Дата локального создания не является датой получения исходного PDF.
            extracted_at = datetime.now().astimezone().isoformat(timespec="microseconds")
            plan = plan_extracted_text(
                parent_artifact,
                text,
                extraction_method=extraction_method,
                extraction_version=extraction_version,
                extracted_at=extracted_at,
                existing_artifacts=known_artifacts,
                ocr_version=ocr_version,
                rights_record_ids=() if scope is not None else None,
                scope=scope,
                store=store,
            )

            if scope is not None:
                plan = attach_derived_storage(
                    plan,
                    scope=scope,
                    parent=parent_artifact,
                    store=store,
                    at=extracted_at,
                )

            text_artifact = plan.artifacts[0]
            reused = any(
                artifact.get("artifact_id") == text_artifact["artifact_id"]
                for artifact in known_artifacts
            )
            plans.append(plan)
            _remember_artifact(known_artifacts, text_artifact)
            report_records.append(
                _report_record(
                    registration,
                    extracted_at=saved["created_at"] if saved is not None else extracted_at,
                    status="reused" if reused else "registered",
                    parent_artifact=parent_artifact,
                    text=text,
                    extraction_method=extraction_method,
                    settings=settings,
                    ocr_attempted=ocr_attempted,
                    ocr_version=ocr_version,
                    automatic_readability=True,
                    text_artifact=text_artifact,
                    reused=reused,
                    page_export_manifest_path=page_export_manifest_path,
                    page_exported_pages=page_exported_pages,
                )
            )
            print(
                f"  {'повторно использован' if reused else 'подготовлен'}: "
                f"{extraction_method}, {len(text)} симв."
            )

        except EXPECTED_EXTRACTION_ERRORS as exception:
            failed_count += 1
            report_records.append(
                _report_record(
                    registration,
                    extracted_at=extracted_at,
                    status="failed",
                    parent_artifact=parent_artifact,
                    text=text,
                    extraction_method=extraction_method,
                    settings=settings,
                    ocr_attempted=ocr_attempted,
                    ocr_version=ocr_version,
                    automatic_readability=automatic_readability,
                    page_export_manifest_path=page_export_manifest_path,
                    page_exported_pages=page_exported_pages,
                    exception=exception,
                )
            )
            print(f"  ошибка: {exception}", file=sys.stderr)

    if plans:
        combined = _combine_plans(plans)
        if reviewed_inputs is not None:
            result = reviewed_inputs.commit(store, combined, dry_run=options.dry_run)
        else:
            result = store.commit(
                combined, dry_run=options.dry_run, expected_snapshot_hashes=expected_snapshot_hashes,
            )

        _print_commit_result(result)

    else:
        print("Нет текстов, подготовленных для регистрации.")

    if options.dry_run:
        print("Отчёт не записан: включён режим --dry-run.")

    else:
        _write_jsonl_atomic(report_path, report_records)
        print(f"Отчёт: {report_path}")

    print(
        "Итого: "
        f"карточек={len(registrations)}, "
        f"текстов={len(plans)}, "
        f"нечитаемых={unreadable_count}, "
        f"ошибок={failed_count}"
    )

    return 1 if failed_count else 0


def main() -> int:
    """Запустить обработку аргументов командной строки."""

    return run_extraction()


if __name__ == "__main__":
    raise SystemExit(main())
