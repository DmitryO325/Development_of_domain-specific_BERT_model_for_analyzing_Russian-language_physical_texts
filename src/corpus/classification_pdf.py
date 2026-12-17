"""Поиск исходных классификационных кодов в первых страницах зарегистрированных PDF."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf

from .classification_codes import extract_classification_codes
from .h2_candidate_export import _checked_path
from .manifests import sha256_bytes

PDF_EXTRACTION_VERSION = "classification-pdf-text-layer-v2"
PDF_READ_ERRORS = (RuntimeError, ValueError, pymupdf.mupdf.FzErrorBase)
MAX_PDF_PAGES = 2


def _read_pages(
    content: bytes, page_limit: int,
) -> tuple[list[tuple[int, str]], int | None, list[dict[str, Any]]]:
    """Прочитать ограниченный текстовый слой, сохранив отказы и диагностику PDF."""

    pages: list[tuple[int, str]] = []
    page_count: int | None = None
    deferred: list[dict[str, Any]] = []
    display_errors = pymupdf.TOOLS.mupdf_display_errors()
    display_warnings = pymupdf.TOOLS.mupdf_display_warnings()
    pymupdf.TOOLS.mupdf_warnings(reset=True)
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)

    try:
        with pymupdf.open(stream=content, filetype="pdf") as document:
            if not document.is_pdf:
                deferred.append({"reason": "pdf_not_pdf", "detail": "Сохранённые байты имеют другой формат"})

            elif document.needs_pass:
                deferred.append({"reason": "pdf_encrypted", "detail": "PDF требует пароль"})

            elif document.is_repaired:
                deferred.append({
                    "reason": "pdf_repaired",
                    "detail": "PyMuPDF восстановил повреждённую структуру; нужна проверка PDF",
                })

            else:
                page_count = document.page_count

                if not isinstance(page_count, int) or page_count < 0:
                    raise ValueError("Не удалось определить число страниц PDF")

                if not page_count:
                    deferred.append({"reason": "pdf_empty", "detail": "PDF не содержит страниц"})

                for page_index in range(min(page_limit, page_count)):
                    try:
                        text = document.load_page(page_index).get_text("text", sort=False)

                        if not isinstance(text, str):
                            raise ValueError("PyMuPDF не вернул строковый текст страницы")

                    except PDF_READ_ERRORS as exception:
                        deferred.append({
                            "reason": "pdf_page_unreadable", "detail": str(exception),
                            "page_index": page_index, "page_number": page_index + 1,
                        })
                        continue

                    pages.append((page_index, text))

                    if not text.strip():
                        deferred.append({
                            "reason": "pdf_no_text_layer",
                            "detail": "На выбранной странице нет доступного текста; OCR не запускался",
                            "page_index": page_index, "page_number": page_index + 1,
                        })

    except PDF_READ_ERRORS as exception:
        deferred.append({"reason": "pdf_unreadable", "detail": str(exception)})

    finally:
        diagnostics = pymupdf.TOOLS.mupdf_warnings(reset=True)
        pymupdf.TOOLS.mupdf_display_errors(display_errors)
        pymupdf.TOOLS.mupdf_display_warnings(display_warnings)

        if diagnostics:
            # Нативные сообщения сохраняются в отчёте, а не заполняют терминал
            # тысячами строк при обработке большого локального корпуса.
            deferred.append({"reason": "pdf_diagnostics", "detail": diagnostics})

    return pages, page_count, deferred


def extract_pdf_classification_codes(
    project_root: Path, work: dict[str, Any], artifact: dict[str, Any], *, page_limit: int = 2,
) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], dict[str, Any]]:
    """Проверить точные PDF-байты и вернуть находки со страницами, не создавая TXT."""

    if type(page_limit) is not int or not 1 <= page_limit <= MAX_PDF_PAGES:
        raise ValueError("Число просматриваемых страниц PDF должно быть равно 1 или 2")

    if artifact.get("work_id") != work.get("work_id") or not work.get("work_id"):
        raise ValueError("PDF-артефакт должен относиться к выбранной зарегистрированной работе")

    if (
        artifact.get("representation") != "pdf" or artifact.get("content_role") != "full_text"
        or artifact.get("acquisition_status") not in {"retrieved", "recorded"}
    ):
        raise ValueError("Ожидается зарегистрированный полученный PDF полного текста")

    if not isinstance(artifact.get("path"), str) or not artifact.get("retrievals"):
        raise ValueError("PDF-артефакт должен иметь путь и события получения")

    root = Path(project_root).resolve()
    path = _checked_path(root, Path(artifact["path"]))

    if not path.is_relative_to(root / "data") or not path.is_file():
        raise ValueError(f"Ожидается обычный PDF-файл внутри data/: {path}")

    content = path.read_bytes()
    digest = sha256_bytes(content)

    if (
        digest != artifact.get("sha256") or len(content) != artifact.get("bytes")
        or artifact.get("artifact_id") != f"sha256:{digest}"
    ):
        raise ValueError(f"Байты или SHA-256 PDF не совпадают с реестром: {path}")

    # Проверка пути и идентичности байтов остаётся вне обработки ошибок PDF:
    # подмена зарегистрированного свидетельства должна остановить весь пакет.
    pages, page_count, deferred = _read_pages(content, page_limit)
    retrieval = artifact["retrievals"][0]
    source = {
        "kind": "registered_pdf", "path": path.relative_to(root).as_posix(),
        "sha256": digest, "bytes": len(content),
        "source_url": retrieval["retrieved_url"], "retrieved_at": retrieval["retrieved_at"],
        "retrievals": artifact["retrievals"], "artifact_record_id": artifact["artifact_record_id"],
        "parent_artifact_id": artifact["parent_artifact_id"], "representation": "pdf",
        "extraction_version": PDF_EXTRACTION_VERSION, "pymupdf_version": pymupdf.VersionBind,
        "extraction_method": "pymupdf.Page.get_text(text, sort=False)",
        "page_count": page_count, "page_limit": page_limit,
        "text_scope": "selected_pages", "line_number_scope": "page",
    }
    findings: list[tuple[dict[str, Any], dict[str, Any]]] = []
    has_read_issues = any(item["reason"] != "pdf_no_text_layer" for item in deferred)

    for page_index, text in pages:
        page_source = {**source, "page_index": page_index, "page_number": page_index + 1}

        for group in extract_classification_codes(text, pdf_page=True):
            group["flags"].append("pdf_text_layer")

            if has_read_issues:
                group["flags"].append("pdf_read_issue")

            findings.append((group, page_source))

    report = {
        "pages_scanned": len(pages),
        "pages_with_text": sum(bool(text.strip()) for _, text in pages),
        "deferred": [{"work_id": work["work_id"], "source": source, **item} for item in deferred],
    }

    return findings, report
