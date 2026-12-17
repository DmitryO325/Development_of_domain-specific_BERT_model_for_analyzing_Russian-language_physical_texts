"""Разбор открытого архива журнала СГУ «Прикладная нелинейная динамика»."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urljoin, urlsplit

import pymupdf
from bs4 import BeautifulSoup

from src.corpus.identity import normalize_doi

ORIGIN = "https://andjournal.sgu.ru"
ARCHIVE = f"{ORIGIN}/ru/journal/issues"
ISSUE_PATH = re.compile(r"/ru/journal/[0-9]{4}/[0-9]+(?:-[0-9]+)?/?")
ARTICLE_PATH = re.compile(r"/ru/articles/[a-zA-Z0-9_-]+/?")
PDF_PATH = re.compile(r"/sites/andjournal\.sgu\.ru/files/text-pdf/(?:[A-Za-z0-9_().-]+/)*[A-Za-z0-9_().-]+\.pdf", re.IGNORECASE)
PHYSICS = re.compile(r"физик|радиофиз|оптик|магнит|магнон|спинов|феррит|лазер|плазм|полупроводник|"
                     r"электронн|механик|колебаний и волн|нелинейные волны|теория колебаний|"
                     r"теоретическая физика|резонатор|солитон|гироскоп|фотон|графен|осциллятор", re.IGNORECASE)
PHYSICS_UDC = re.compile(r"(?:^|[^0-9.])53(?:[0-9]|[.,;:+/()\s-]|$)")
PHYSICS_TERMS = re.compile(
    r"автоколеба|π.мод|цепочк.{0,16}тоды|течени.{0,40}жидкост|турбулент|электромагнит|"
    r"упруг.{0,14}волн|ферромагнит|ультразвук|электрическ.{0,16}пол[ея]|гидродинамик|кристалл|"
    r"электростат|терагерц|фонон|диэлектри|дисперси.{0,10}волн|рассеяни.{0,15}волн",
    re.IGNORECASE,
)


def resource_kind(url: str) -> str | None:
    """Распознать адрес внутри официального русскоязычного архива."""

    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "andjournal.sgu.ru" or parsed.fragment:
        return None

    path = parsed.path
    if path == "/ru/journal/issues" and (not parsed.query or re.fullmatch(r"page=[0-9]+", parsed.query)):
        return "archive"
    if parsed.query:
        return None
    if path == "/robots.txt":
        return "robots"
    if ISSUE_PATH.fullmatch(path):
        return "issue"
    if ARTICLE_PATH.fullmatch(path) and path.rstrip("/") != "/ru/articles/list":
        return "article"
    if PDF_PATH.fullmatch(path) and not any(part in {"..", ".", "en"} for part in path.split("/")):
        return "pdf"

    return None


def validate_url(url: str) -> None:
    """Отвергнуть внешние ссылки, переводы, служебные страницы и обход каталогов."""

    if resource_kind(url) is None:
        raise ValueError(f"Вне разрешённого архива СГУ: {url}")


def discover(html: bytes, url: str) -> list[str]:
    """Достать ссылки выпусков или статей непосредственно из оглавления."""

    kind = resource_kind(url)
    if kind not in {"issue", "archive"}:
        raise ValueError("Ожидался адрес архива или выпуска")

    wanted = {"archive", "issue"} if kind == "archive" else {"article"}
    document = BeautifulSoup(html, "html.parser")
    result: dict[str, None] = {}
    links = document.select(".view-id-articles_in_journal .views-field-title-field a[href]" if kind == "issue" else "a[href]")
    for link in links:
        target = urljoin(url, str(link["href"]))
        if target != url and resource_kind(target) in wanted:
            result[target] = None

    if not result:
        raise ValueError(f"В оглавлении не обнаружено ссылок: {url}")

    return list(result)


def normalized_title(title: str) -> str:
    """Нормализовать заглавие для проверки совпадений."""

    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", title).casefold()))


def article_metadata(html: bytes, url: str) -> dict[str, str | None]:
    """Проверить язык оригинала, ссылку на отдельную статью, авторство и её лицензию."""

    document = BeautifulSoup(html, "html.parser")

    def field(name: str) -> str:
        """Прочитать издательское поле без подписи."""

        item = document.select_one(f".field-name-field-{name} .field-items")
        return item.get_text(" ", strip=True) if item else ""

    title_element = document.select_one("h1.page-title")
    title = title_element.get_text(" ", strip=True) if title_element else ""
    if field("language") != "русский" or field("typersci") not in {"Научная статья", "Обзорная статья", "Краткое сообщение"}:
        raise ValueError("Издатель не подтвердил русский оригинал или научный жанр")
    if not PHYSICS.search(title) and re.search(r"медицин|сердечн|анатом|поведенч|психолог|пациент", title, re.IGNORECASE):
        raise ValueError("Тематическая связь с физикой требует проверки")
    title_and_topics = title + " " + field("key-words")
    physics_udc = PHYSICS_UDC.search(field("udk"))
    physical_classification = physics_udc and PHYSICS_TERMS.search(title_and_topics)
    if (field("typersci") == "Краткое сообщение" and not PHYSICS.search(title)
            and not (physics_udc and PHYSICS_TERMS.search(title))):
        raise ValueError("Физическая тематика краткого сообщения требует ручной проверки")
    if not (PHYSICS.search(title + " " + field("heading")) or physical_classification):
        raise ValueError("Физическая тематика требует ручной проверки")

    pdf = document.select_one(".field-name-field-text-pdf a[href]")
    pdf_url = urljoin(url, str(pdf["href"])) if pdf else ""
    if resource_kind(pdf_url) != "pdf":
        raise ValueError("Нет разрешённого адреса полного PDF на русском языке")

    license_url = None
    for link in document.select("a[href]"):
        href = str(link["href"])
        if (re.fullmatch(r"https?://creativecommons\.org/licenses/by/4\.0/(?:deed\.ru)?", href)
                and link.parent and "Статья опубликована на условиях лицензии" in link.parent.get_text(" ", strip=True)):
            license_url = href
            break
    if license_url is None:
        raise ValueError("Нет указания лицензии CC BY 4.0 для конкретной статьи")

    heading = next((item for item in document.select("h4") if item.get_text(strip=True) == "Для цитирования:"), None)
    citation = heading.find_next_sibling("p") if heading else None
    authors = citation.find("i") if citation else None
    if not title or not authors or not citation:
        raise ValueError("Не удалось подтвердить название и авторов")

    return {
        "canonical_url": url, "pdf_url": pdf_url, "title": title, "doi": normalize_doi(field("doi")),
        "language": "ru", "license": "CC BY 4.0", "license_url": license_url,
        "authors_as_published": authors.get_text(" ", strip=True), "citation": citation.get_text(" ", strip=True),
        "journal": "Известия вузов. Прикладная нелинейная динамика", "issue": field("journal-link"),
        "rubric": field("heading"), "udc": field("udk"),
    }


def verify_pdf(body: bytes, title: str, doi: str | None) -> tuple[int, int]:
    """Убедиться, что получен русский текст именно запрошенной публикации."""

    if not body.startswith(b"%PDF-"):
        raise ValueError("Полученный файл не имеет сигнатуры PDF")
    try:
        with pymupdf.open(stream=body, filetype="pdf") as document:
            if document.is_encrypted or len(document) < 2:
                raise ValueError("PDF зашифрован или содержит меньше двух страниц")
            pages = []
            for page_index in range(len(document)):
                text = document.load_page(page_index).get_text("text")
                if not isinstance(text, str):
                    raise TypeError("PyMuPDF вернул некорректный текстовый слой")
                pages.append(text)
    except pymupdf.FileDataError as exception:
        raise ValueError("Повреждённый PDF") from exception

    first = "\n".join(pages[:2])
    if doi:
        if doi.casefold() not in re.sub(r"\s+", "", first).casefold():
            raise ValueError("DOI карточки не найден на первых страницах PDF")
    elif normalized_title(title) not in normalized_title(first):
        raise ValueError("Название статьи без DOI не подтверждено первой страницей PDF")

    words = len(re.findall(r"[А-Яа-яЁё]{3,}", "\n".join(pages)))
    if words < 200:
        raise ValueError("Для подтверждения русского полного текста нужна проверка скана")

    return len(pages), words
